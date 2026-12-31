"""Offline contract tests for the Saaras v4, Bulbul v3 and Sarvam-105B adapters.

Requests are captured by an injected MockTransport. Each refusal case proves that nothing reaches
the wire. Synthetic audio and synthetic text only.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from app.modules.ai.sarvam.contract import (
    PROVIDER_LANGUAGE,
    STT_MAX_SECONDS,
    STT_MAX_UPLOAD_BYTES,
    TTS_MAX_CHARS,
    AppLocale,
)
from app.modules.ai.sarvam.failures import Billing, FailureKind, ProviderFailureError
from app.modules.ai.sarvam.stt import SarvamSpeechToText, inspect_wav
from app.modules.ai.sarvam.transport import RetryPolicy, SarvamTransport
from app.modules.ai.sarvam.tts import SarvamTextToSpeech, decode_wav

from tests.unit.sarvam_support import (
    SYNTHETIC_KEY,
    Clock,
    Recorder,
    audio_b64,
    ok_json,
    wav_bytes,
)

FAR_DEADLINE_OFFSET = 60.0


def _transport(recorder: Recorder, clock: Clock) -> SarvamTransport:
    return SarvamTransport(
        api_key=SYNTHETIC_KEY,
        transport=httpx.MockTransport(recorder.handler),
        retry=RetryPolicy(max_attempts=1),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


def _deadline(clock: Clock) -> float:
    return clock.now + FAR_DEADLINE_OFFSET


# ---------------------------------------------------------------- speech to text (Saaras v4)


STT_OK: dict[str, Any] = {
    "request_id": "req-synthetic-1",
    "transcript": "Mason needed for two days in Bengaluru",
    "language_code": "en-IN",
    "extra_provider_field": "ignored",
}


@pytest.mark.parametrize(
    ("locale", "provider_code"),
    [(AppLocale.EN, "en-IN"), (AppLocale.HI, "hi-IN"), (AppLocale.OR, "od-IN")],
)
async def test_stt_multipart_request_uses_the_approved_model_and_locale_mapping(
    locale: AppLocale, provider_code: str
) -> None:
    recorder, clock = Recorder([ok_json(STT_OK)]), Clock()
    stt = SarvamSpeechToText(_transport(recorder, clock))
    await stt.transcribe(
        audio=wav_bytes(seconds=2),
        media_type="audio/wav",
        locale=locale,
        deadline=_deadline(clock),
    )
    sent = recorder.requests[0]
    assert str(sent.url).endswith("/speech-to-text")
    assert sent.headers["content-type"].startswith("multipart/form-data")
    assert sent.headers["api-subscription-key"] == SYNTHETIC_KEY
    body = sent.content
    assert b'name="model"\r\n\r\nsaaras:v4' in body
    assert b'name="mode"\r\n\r\ntranscribe' in body
    assert f'name="language_code"\r\n\r\n{provider_code}'.encode() in body
    assert b'name="file"; filename="audio.wav"' in body


def test_odia_maps_to_od_in_and_never_or_in() -> None:
    assert PROVIDER_LANGUAGE[AppLocale.OR] == "od-IN"
    assert "or-IN" not in PROVIDER_LANGUAGE.values()


async def test_stt_success_returns_transcript_and_conservative_billed_seconds() -> None:
    recorder, clock = Recorder([ok_json(STT_OK)]), Clock()
    result = await SarvamSpeechToText(_transport(recorder, clock)).transcribe(
        audio=wav_bytes(seconds=2.4),
        media_type="audio/wav",
        locale=AppLocale.EN,
        deadline=_deadline(clock),
    )
    assert result.transcript == STT_OK["transcript"]
    assert result.language_code == "en-IN"
    assert result.request_id == "req-synthetic-1"
    assert result.billed_seconds == 3  # 2.4 s rounds up; never below the audio length


@pytest.mark.parametrize(
    ("audio", "media_type"),
    [
        (wav_bytes(), "audio/mpeg"),  # unsupported content type
        (wav_bytes(), "audio/webm"),
        (b"", "audio/wav"),  # empty
        (b"not a wav file at all", "audio/wav"),
        (wav_bytes(channels=3), "audio/wav"),  # more than two channels
        (wav_bytes(width=1), "audio/wav"),  # not 16-bit
        (wav_bytes(seconds=STT_MAX_SECONDS + 1), "audio/wav"),  # longer than thirty seconds
        (wav_bytes(rate=96_000), "audio/wav"),  # above 48 kHz
        (b"RIFF" + b"\x00" * (STT_MAX_UPLOAD_BYTES + 10) + b"WAVE", "audio/wav"),  # oversized
    ],
)
async def test_invalid_audio_is_refused_locally_and_never_transmitted(
    audio: bytes, media_type: str
) -> None:
    recorder, clock = Recorder([ok_json(STT_OK)]), Clock()
    with pytest.raises(ProviderFailureError) as caught:
        await SarvamSpeechToText(_transport(recorder, clock)).transcribe(
            audio=audio, media_type=media_type, locale=AppLocale.EN, deadline=_deadline(clock)
        )
    assert caught.value.kind is FailureKind.INPUT_REFUSED
    assert caught.value.billing is Billing.NOT_SENT
    assert recorder.requests == []


def test_thirty_seconds_at_forty_eight_kilohertz_stereo_is_the_accepted_boundary() -> None:
    info = inspect_wav(wav_bytes(seconds=30, rate=48_000, channels=2), "audio/wav")
    assert info.billed_seconds == 30
    assert info.channels == 2


@pytest.mark.parametrize(
    "bad_body",
    [
        {"transcript": "   "},  # empty
        {"transcript": "hello\x07world"},  # control character
        {"transcript": "ok", "language_code": "xx-XX"},  # undocumented language
        {"transcript": "x" * 20_001},  # over the proposed bound
        {"language_code": "en-IN"},  # missing transcript
        {"transcript": 42},  # wrong type
    ],
)
async def test_malformed_stt_responses_are_unknown(bad_body: dict[str, Any]) -> None:
    recorder, clock = Recorder([ok_json(bad_body)]), Clock()
    with pytest.raises(ProviderFailureError) as caught:
        await SarvamSpeechToText(_transport(recorder, clock)).transcribe(
            audio=wav_bytes(),
            media_type="audio/wav",
            locale=AppLocale.HI,
            deadline=_deadline(clock),
        )
    assert caught.value.kind is FailureKind.MALFORMED_RESPONSE
    assert caught.value.billing is Billing.UNKNOWN


# ---------------------------------------------------------------- text to speech (Bulbul v3)


def _tts_body(audio: str = "", *, n: int = 1) -> dict[str, Any]:
    return {"request_id": "tts-synthetic-1", "audios": [audio or audio_b64()] * n}


async def test_tts_request_is_exact_and_caching_is_disabled() -> None:
    recorder, clock = Recorder([ok_json(_tts_body())]), Clock()
    await SarvamTextToSpeech(_transport(recorder, clock)).synthesize(
        text="नमस्ते, कल सुबह सात बजे",
        locale=AppLocale.HI,
        speaker="shubh",
        deadline=_deadline(clock),
    )
    sent = json.loads(recorder.requests[0].content)
    assert set(sent) == {
        "text",
        "language_code",
        "speaker",
        "model",
        "speech_sample_rate",
        "output_audio_codec",
        "enable_cached_responses",
        "enable_preprocessing",
    }
    assert sent["model"] == "bulbul:v3"
    assert sent["language_code"] == "hi-IN"
    assert sent["speaker"] == "shubh"
    assert sent["output_audio_codec"] == "wav"
    assert sent["speech_sample_rate"] == 22050
    assert sent["enable_cached_responses"] is False
    assert sent["enable_preprocessing"] is False


async def test_tts_success_returns_decoded_wav_and_exact_character_usage() -> None:
    recorder, clock = Recorder([ok_json(_tts_body())]), Clock()
    text = "Mason job at Whitefield, two days"
    result = await SarvamTextToSpeech(_transport(recorder, clock)).synthesize(
        text=text, locale=AppLocale.EN, speaker="shubh", deadline=_deadline(clock)
    )
    assert result.wav[:4] == b"RIFF"
    assert result.characters == len(text)
    assert result.request_id == "tts-synthetic-1"


@pytest.mark.parametrize(
    ("text", "speaker"),
    [
        ("hello", "aditya"),  # valid for v3 but not approved for this product
        ("hello", "simran_en_customer"),  # bulbul:v4-flash persona, never used
        ("hello", "unknown_voice"),
        ("", "shubh"),  # empty
        ("   ", "shubh"),
        ("x" * (TTS_MAX_CHARS + 1), "shubh"),  # over the documented limit
        ("hello\x07", "shubh"),  # control character
    ],
)
async def test_unapproved_or_invalid_tts_requests_never_reach_the_provider(
    text: str, speaker: str
) -> None:
    recorder, clock = Recorder([ok_json(_tts_body())]), Clock()
    with pytest.raises(ProviderFailureError) as caught:
        await SarvamTextToSpeech(_transport(recorder, clock)).synthesize(
            text=text, locale=AppLocale.EN, speaker=speaker, deadline=_deadline(clock)
        )
    assert caught.value.kind is FailureKind.INPUT_REFUSED
    assert recorder.requests == []


@pytest.mark.parametrize(
    "body",
    [
        {"audios": []},  # no audio
        {"audios": ["", ""]},  # more than one clip
        {"audios": ["!!!not-base64!!!"]},  # invalid base64
        {"audios": [base64.b64encode(b"not a wav").decode()]},  # wrong format
        {"audios": [base64.b64encode(b"").decode()]},  # empty decoded audio
        {"audios": 5},  # wrong type
    ],
)
async def test_malformed_tts_responses_are_unknown(body: dict[str, Any]) -> None:
    recorder, clock = Recorder([ok_json(body)]), Clock()
    with pytest.raises(ProviderFailureError) as caught:
        await SarvamTextToSpeech(_transport(recorder, clock)).synthesize(
            text="hello", locale=AppLocale.EN, speaker="shubh", deadline=_deadline(clock)
        )
    assert caught.value.kind is FailureKind.MALFORMED_RESPONSE
    assert caught.value.billing is Billing.UNKNOWN


def test_oversized_decoded_audio_is_refused_as_oversized_response() -> None:
    from app.modules.ai.sarvam.contract import TTS_MAX_DECODED_AUDIO_BYTES

    big = b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * TTS_MAX_DECODED_AUDIO_BYTES
    with pytest.raises(ProviderFailureError) as caught:
        decode_wav([base64.b64encode(big).decode()])
    assert caught.value.kind is FailureKind.OVERSIZED_RESPONSE
