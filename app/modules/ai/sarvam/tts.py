"""Text-to-speech: Bulbul v3 over the verified REST endpoint.

Only approved speakers and approved application locales are accepted. Arbitrary text is never
synthesised from user input directly: callers pass a template-bounded text. Caching is always
disabled at the provider (``enable_cached_responses=false``), because private caching belongs to the
authorised voice-feature implementation with its own retention rules.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass

from pydantic import Field, ValidationError

from app.modules.ai.outputs import StrictModel
from app.modules.ai.sarvam.contract import (
    PROVIDER_LANGUAGE,
    TTS_APPROVED_SPEAKERS,
    TTS_MAX_CHARS,
    TTS_MAX_DECODED_AUDIO_BYTES,
    TTS_MAX_RESPONSE_BYTES,
    TTS_MODEL,
    TTS_PATH,
    TTS_SAMPLE_RATE_HZ,
    TTS_V3_SPEAKERS,
    AppLocale,
)
from app.modules.ai.sarvam.failures import FailureKind, ProviderFailureError
from app.modules.ai.sarvam.stt import WavError, validate_wav_structure
from app.modules.ai.sarvam.transport import BeforeAttempt, SarvamTransport


class _TtsEnvelope(StrictModel):
    model_config = StrictModel.model_config | {"extra": "ignore"}

    request_id: str | None = None
    audios: list[str] = Field(min_length=1, max_length=1)


@dataclass(frozen=True, slots=True)
class TtsResult:
    wav: bytes
    request_id: str | None
    characters: int


def validate_tts_request(text: str, locale: AppLocale, speaker: str) -> None:
    """Local refusals. Raised before any transmission, so they are ``NOT_SENT``."""
    if speaker not in TTS_APPROVED_SPEAKERS or speaker not in TTS_V3_SPEAKERS:
        raise ProviderFailureError(FailureKind.INPUT_REFUSED)
    if locale not in PROVIDER_LANGUAGE:
        raise ProviderFailureError(FailureKind.INPUT_REFUSED)
    if not text.strip() or len(text) > TTS_MAX_CHARS:
        raise ProviderFailureError(FailureKind.INPUT_REFUSED)
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        raise ProviderFailureError(FailureKind.INPUT_REFUSED)


def decode_wav(audios: list[str]) -> bytes:
    """Strict base64 and WAV-header validation of the returned audio. Failures are UNKNOWN."""
    try:
        data = base64.b64decode(audios[0], validate=True)
    except (binascii.Error, ValueError, IndexError) as exc:
        raise ProviderFailureError(FailureKind.MALFORMED_RESPONSE) from exc
    if not data:
        raise ProviderFailureError(FailureKind.MALFORMED_RESPONSE)
    if len(data) > TTS_MAX_DECODED_AUDIO_BYTES:
        raise ProviderFailureError(FailureKind.OVERSIZED_RESPONSE)
    try:
        # Structure is checked from the bytes, not from the provider's declared metadata.
        validate_wav_structure(data)
    except WavError as exc:
        raise ProviderFailureError(FailureKind.MALFORMED_RESPONSE) from exc
    return data


def parse_tts_response(raw: bytes, *, characters: int) -> TtsResult:
    try:
        envelope = _TtsEnvelope.model_validate_json(raw, strict=True)
    except (ValidationError, ValueError) as exc:
        raise ProviderFailureError(FailureKind.MALFORMED_RESPONSE) from exc
    wav = decode_wav(envelope.audios)
    return TtsResult(wav=wav, request_id=envelope.request_id, characters=characters)


class SarvamTextToSpeech:
    def __init__(self, transport: SarvamTransport) -> None:
        self._transport = transport

    async def synthesize(
        self,
        *,
        text: str,
        locale: AppLocale,
        speaker: str,
        deadline: float,
        before_attempt: BeforeAttempt | None = None,
    ) -> TtsResult:
        validate_tts_request(text, locale, speaker)
        payload = {
            "text": text,
            "language_code": PROVIDER_LANGUAGE[locale],
            "speaker": speaker,
            "model": TTS_MODEL,
            "speech_sample_rate": TTS_SAMPLE_RATE_HZ,
            "output_audio_codec": "wav",
            "enable_cached_responses": False,
            "enable_preprocessing": False,
        }
        raw = await self._transport.post(
            TTS_PATH,
            build=lambda: {"json": payload},
            max_response_bytes=TTS_MAX_RESPONSE_BYTES,
            deadline=deadline,
            before_attempt=before_attempt,
        )
        # Billing is per character of the text we sent: exact, independent of the response.
        return parse_tts_response(raw, characters=len(text))


__all__ = ["SarvamTextToSpeech", "TtsResult", "decode_wav", "parse_tts_response"]
