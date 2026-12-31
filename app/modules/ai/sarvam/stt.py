"""Speech-to-text: Saaras v4 over the verified REST endpoint.

Input is validated locally before anything is sent. A refusal is ``NOT_SENT`` and never reaches the
provider. Raw audio is held only in memory for the request and is never logged, traced or stored.
"""

from __future__ import annotations

import io
import math
import wave
from dataclasses import dataclass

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


def inspect_wav(data: bytes, media_type: str) -> WavInfo:
    """Validate a 16-bit PCM WAV upload with the standard library. Refusals are ``NOT_SENT``."""

    def refuse() -> ProviderFailureError:
        return ProviderFailureError(FailureKind.INPUT_REFUSED)

    if media_type not in _ACCEPTED_MEDIA:
        raise refuse()
    if not data or len(data) > STT_MAX_UPLOAD_BYTES:
        raise refuse()
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise refuse()
    try:
        with wave.open(io.BytesIO(data), "rb") as handle:
            channels = handle.getnchannels()
            sample_rate = handle.getframerate()
            width = handle.getsampwidth()
            frames = handle.getnframes()
    except (wave.Error, EOFError) as exc:
        raise refuse() from exc
    if width != 2 or not 1 <= channels <= STT_MAX_CHANNELS:
        raise refuse()
    if not _MIN_SAMPLE_RATE_HZ <= sample_rate <= STT_MAX_SAMPLE_RATE_HZ:
        raise refuse()
    if frames <= 0 or frames / sample_rate > STT_MAX_SECONDS:
        raise refuse()
    return WavInfo(sample_rate=sample_rate, channels=channels, frames=frames)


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
