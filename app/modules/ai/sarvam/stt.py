"""Speech-to-text: Saaras v4 over the verified REST endpoint.

Input is validated locally before anything is sent. A refusal is ``NOT_SENT`` and never reaches the
provider. Raw audio is held only in memory for the request and is never logged, traced or stored.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from typing import Final

from pydantic import Field, ValidationError, field_validator

from app.modules.ai.outputs import StrictModel
from app.modules.ai.sarvam.contract import (
    PROVIDER_LANGUAGE,
    STT_MAX_CHANNELS,
    STT_MAX_RESPONSE_BYTES,
    STT_MAX_SAMPLE_RATE_HZ,
    STT_MAX_SECONDS,
    STT_MAX_TRANSCRIPT_CHARS,
    STT_MAX_UPLOAD_BYTES,
    STT_MODE,
    STT_MODEL,
    STT_PATH,
    STT_RESPONSE_LANGUAGES,
    AppLocale,
)
from app.modules.ai.sarvam.failures import FailureKind, ProviderFailureError
from app.modules.ai.sarvam.transport import BeforeAttempt, SarvamTransport

_ACCEPTED_MEDIA = frozenset({"audio/wav", "audio/x-wav"})
_MIN_SAMPLE_RATE_HZ = 8_000


@dataclass(frozen=True, slots=True)
class WavInfo:
    sample_rate: int
    channels: int
    frames: int

    @property
    def billed_seconds(self) -> int:
        """Billed per second, rounded up. Conservative: never less than the audio length."""
        return math.ceil(self.frames / self.sample_rate)


class WavError(ValueError):
    """The bytes are not a WAV file this product accepts. Raised by the structural walker only."""


_PCM_TAG: Final = 1
_EXTENSIBLE_TAG: Final = 0xFFFE
_PCM_SUBFORMAT: Final = b"\x01\x00"  # first two bytes of the KSDATAFORMAT_SUBTYPE_PCM GUID


def validate_wav_structure(data: bytes) -> WavInfo:
    """Walk the RIFF chunk list with the standard library and validate every declared size.

    Declared sizes are checked against the bytes actually present, so a truncated or padded file is
    refused rather than read as shorter or longer than it is. Only 16-bit PCM is accepted. This
    checks structure only; the product limits (channels, rate, duration) are applied by
    ``inspect_wav``.
    """
    if len(data) < 12 or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise WavError("not_riff_wave")
    riff_end = 8 + struct.unpack_from("<I", data, 4)[0]
    if riff_end > len(data) or len(data) - riff_end > 1:
        # Truncated (declared beyond the bytes present) or trailing data beyond one pad byte.
        raise WavError("riff_size_mismatch")
    fmt: tuple[int, int, int, int, int, int] | None = None
    offset = 12
    while offset + 8 <= riff_end:
        chunk_id = data[offset : offset + 4]
        size = struct.unpack_from("<I", data, offset + 4)[0]
        body = offset + 8
        if body + size > riff_end:
            raise WavError("chunk_truncated")
        if chunk_id == b"fmt ":
            if size < 16 or fmt is not None:
                raise WavError("fmt_invalid")
            tag, channels, rate, byte_rate, block_align, bits = struct.unpack_from(
                "<HHIIHH", data, body
            )
            if tag == _EXTENSIBLE_TAG:
                if size < 40 or struct.unpack_from("<H", data, body + 16)[0] < 22:
                    raise WavError("extensible_fmt_invalid")
                if data[body + 24 : body + 26] != _PCM_SUBFORMAT:
                    raise WavError("not_pcm")
            elif tag != _PCM_TAG:
                raise WavError("not_pcm")
            fmt = (tag, channels, rate, byte_rate, block_align, bits)
        elif chunk_id == b"data":
            if fmt is None:
                raise WavError("data_before_fmt")
            _tag, channels, rate, byte_rate, block_align, bits = fmt
            if bits != 16 or channels < 1 or block_align != channels * 2:
                raise WavError("unsupported_sample_layout")
            if rate <= 0 or byte_rate != rate * block_align:
                raise WavError("byte_rate_mismatch")
            if size == 0 or size % block_align != 0:
                raise WavError("data_not_whole_frames")
            return WavInfo(sample_rate=rate, channels=channels, frames=size // block_align)
        offset = body + size + (size & 1)
    raise WavError("no_data_chunk")


def inspect_wav(data: bytes, media_type: str) -> WavInfo:
    """Validate an uploaded WAV against the product limits. Every refusal is ``NOT_SENT``.

    The media type, the bytes and the declared headers are all checked. None of them is trusted on
    its own, and no filename is read at all.
    """

    def refuse() -> ProviderFailureError:
        return ProviderFailureError(FailureKind.INPUT_REFUSED)

    if media_type not in _ACCEPTED_MEDIA:
        raise refuse()
    if not data or len(data) > STT_MAX_UPLOAD_BYTES:
        raise refuse()
    try:
        info = validate_wav_structure(data)
    except WavError as exc:
        raise refuse() from exc
    if not 1 <= info.channels <= STT_MAX_CHANNELS:
        raise refuse()
    if not _MIN_SAMPLE_RATE_HZ <= info.sample_rate <= STT_MAX_SAMPLE_RATE_HZ:
        raise refuse()
    # Exact integer comparison: frames / rate must not exceed the limit, with no float rounding.
    if info.frames * 1000 > STT_MAX_SECONDS * 1000 * info.sample_rate:
        raise refuse()
    return info


class _SttEnvelope(StrictModel):
    """Provider response. Only the documented fields are read; unknown fields are ignored."""

    model_config = StrictModel.model_config | {"extra": "ignore"}

    request_id: str | None = None
    transcript: str = Field(max_length=STT_MAX_TRANSCRIPT_CHARS)
    language_code: str | None = None

    @field_validator("transcript")
    @classmethod
    def _plain_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty transcript")
        if any(ord(ch) < 32 and ch not in "\n\t" for ch in value):
            raise ValueError("control characters")
        return value

    @field_validator("language_code")
    @classmethod
    def _known_language(cls, value: str | None) -> str | None:
        if value is not None and value not in STT_RESPONSE_LANGUAGES:
            raise ValueError("unknown language")
        return value


@dataclass(frozen=True, slots=True)
class SttResult:
    transcript: str
    language_code: str | None
    request_id: str | None
    billed_seconds: int


def parse_stt_response(raw: bytes, *, billed_seconds: int) -> SttResult:
    try:
        envelope = _SttEnvelope.model_validate_json(raw, strict=True)
    except (ValidationError, ValueError) as exc:
        raise ProviderFailureError(FailureKind.MALFORMED_RESPONSE) from exc
    return SttResult(
        transcript=envelope.transcript,
        language_code=envelope.language_code,
        request_id=envelope.request_id,
        billed_seconds=billed_seconds,
    )


class SarvamSpeechToText:
    def __init__(self, transport: SarvamTransport) -> None:
        self._transport = transport

    async def transcribe(
        self,
        *,
        audio: bytes,
        media_type: str,
        locale: AppLocale,
        deadline: float,
        before_attempt: BeforeAttempt | None = None,
    ) -> SttResult:
        info = inspect_wav(audio, media_type)
        language = PROVIDER_LANGUAGE[locale]

        def build() -> dict[str, object]:
            return {
                "data": {"model": STT_MODEL, "mode": STT_MODE, "language_code": language},
                "files": {"file": ("audio.wav", audio, "audio/wav")},
            }

        raw = await self._transport.post(
            STT_PATH,
            build=build,
            max_response_bytes=STT_MAX_RESPONSE_BYTES,
            deadline=deadline,
            before_attempt=before_attempt,
        )
        return parse_stt_response(raw, billed_seconds=info.billed_seconds)


__all__ = [
    "SarvamSpeechToText",
    "SttResult",
    "WavInfo",
    "inspect_wav",
    "parse_stt_response",
]
