"""Production job-parse provider: Sarvam-105B behind the shared ``LLMProvider`` contract.

Uses Sarvam V2 chat completions (``sarvam-105b``) with reasoning disabled and strict structured
output. The request shape comes from ``llm.build_request``; this module adds no second serialiser.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable

from app.core.config import Settings
from app.core.errors import AppError
from app.modules.ai.providers import BeforeAttempt, LLMRequest, LLMResult, NotSentError
from app.modules.ai.sarvam.contract import AppLocale
from app.modules.ai.sarvam.llm import LLMFeature, SarvamLLM, build_request
from app.modules.ai.sarvam.stt import SarvamSpeechToText, SttResult
from app.modules.ai.sarvam.transport import SarvamTransport
from app.modules.ai.sarvam.tts import SarvamTextToSpeech, TtsResult


class SarvamJobParseProvider:
    """Implements ``app.modules.ai.providers.LLMProvider`` for job parsing."""

    def __init__(
        self,
        transport: SarvamTransport,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._llm = SarvamLLM(transport)
        self._monotonic = monotonic
        self.max_attempts = transport.max_attempts
        # Conservative input bound: the full serialised body minus the user text. This includes the
        # system instruction and the strict schema, so admission never assumes a shorter request.
        body = build_request(LLMFeature.JOB_PARSE, "")
        self.input_overhead_chars = len(json.dumps(body, ensure_ascii=False))

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def complete(
        self, request: LLMRequest, *, before_attempt: BeforeAttempt | None = None
    ) -> LLMResult:
        if request.feature != LLMFeature.JOB_PARSE.value:
            # A different feature cannot be sent through this adapter. Refused before any I/O.
            raise NotSentError("feature_not_supported")
        try:
            # Local validation before any I/O. A refusal here is provably not sent.
            build_request(LLMFeature.JOB_PARSE, request.user_text)
        except AppError as exc:
            raise NotSentError("input_refused") from exc
        deadline = self._monotonic() + request.timeout_seconds
        output = await self._llm.complete(
            feature=LLMFeature.JOB_PARSE,
            user_text=request.user_text,
            deadline=deadline,
            before_attempt=before_attempt,
        )
        return LLMResult(text=output.text, usage=output.usage)


class SarvamSpeechProvider:
    """Production speech-to-text provider: Saaras v4 through the shared async transport.

    Implements the ``SpeechProvider`` contract in ``app.modules.ai.speech``. Only the approved model
    and locale mapping are reachable. Raises ``ProviderFailureError`` with its classification.
    """

    def __init__(
        self,
        transport: SarvamTransport,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._stt = SarvamSpeechToText(transport)
        self._monotonic = monotonic
        self.max_attempts = transport.max_attempts

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def transcribe(
        self,
        *,
        audio: bytes,
        media_type: str,
        locale: AppLocale,
        timeout_seconds: float,
        before_attempt: BeforeAttempt | None = None,
    ) -> SttResult:
        deadline = self._monotonic() + timeout_seconds
        return await self._stt.transcribe(
            audio=audio,
            media_type=media_type,
            locale=locale,
            deadline=deadline,
            before_attempt=before_attempt,
        )


class SarvamTtsProvider:
    """Production text-to-speech provider: Bulbul v3 through the shared async transport.

    Implements the ``TtsProvider`` contract in ``app.modules.ai.tts``. Only the approved model,
    speaker and locale mapping are reachable. Caching is disabled at the provider.
    """

    def __init__(
        self,
        transport: SarvamTransport,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._tts = SarvamTextToSpeech(transport)
        self._monotonic = monotonic
        self.max_attempts = transport.max_attempts

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def synthesize(
        self,
        *,
        text: str,
        locale: AppLocale,
        speaker: str,
        timeout_seconds: float,
        before_attempt: BeforeAttempt | None = None,
    ) -> TtsResult:
        deadline = self._monotonic() + timeout_seconds
        return await self._tts.synthesize(
            text=text,
            locale=locale,
            speaker=speaker,
            deadline=deadline,
            before_attempt=before_attempt,
        )


def build_tts_provider(settings: Settings) -> SarvamTtsProvider | None:
    """Return the production TTS provider, or ``None`` (fail closed) when not configured."""
    if settings.tts_provider.strip().lower() != "sarvam" or settings.tts_api_key is None:
        return None
    transport = SarvamTransport(api_key=settings.tts_api_key.get_secret_value())
    return SarvamTtsProvider(transport)


def build_stt_provider(settings: Settings) -> SarvamSpeechProvider | None:
    """Return the production speech provider, or ``None`` (fail closed) when not configured."""
    if settings.stt_provider.strip().lower() != "sarvam" or settings.stt_api_key is None:
        return None
    transport = SarvamTransport(api_key=settings.stt_api_key.get_secret_value())
    return SarvamSpeechProvider(transport)


def build_llm_provider(settings: Settings) -> SarvamJobParseProvider | None:
    """Return the production provider, or ``None`` (fail closed) when it is not configured.

    A fake is never substituted here: a missing or failed real provider yields no spend at all.
    """
    if settings.llm_provider.strip().lower() != "sarvam" or settings.llm_api_key is None:
        return None
    transport = SarvamTransport(api_key=settings.llm_api_key.get_secret_value())
    return SarvamJobParseProvider(transport)


__all__ = [
    "SarvamJobParseProvider",
    "SarvamSpeechProvider",
    "SarvamTtsProvider",
    "build_llm_provider",
    "build_stt_provider",
    "build_tts_provider",
]
