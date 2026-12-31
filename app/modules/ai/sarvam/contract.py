"""Verified Sarvam HTTP contract constants.

Each value below was checked against the official reference pages on 2026-12-29 (see
``docs/ai/SARVAM_PROVIDER_CONTRACT.md``). Values marked PROPOSED are MoKama product bounds, not
provider limits, and are recorded in ``docs/DECISIONS.md`` for owner confirmation.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

SARVAM_BASE_URL: Final = "https://api.sarvam.ai"
AUTH_HEADER: Final = "api-subscription-key"

STT_PATH: Final = "/speech-to-text"
TTS_PATH: Final = "/text-to-speech"
LLM_PATH: Final = "/v2/chat/completions"  # owner-approved V2 (V1 is legacy; no automatic fallback)

# Approved provider models. Never substituted automatically.
STT_MODEL: Final = "saaras:v4"
STT_MODE: Final = "transcribe"
TTS_MODEL: Final = "bulbul:v3"
LLM_MODEL: Final = "sarvam-105b"


class AppLocale(StrEnum):
    EN = "en"
    HI = "hi"
    OR = "or"


#: Application locale to provider language code. Odia is ``od-IN`` (never ``or-IN``).
PROVIDER_LANGUAGE: Final[dict[AppLocale, str]] = {
    AppLocale.EN: "en-IN",
    AppLocale.HI: "hi-IN",
    AppLocale.OR: "od-IN",
}

# Speech-to-text response language codes (documented). ``unknown`` is a request value only.
STT_RESPONSE_LANGUAGES: Final = frozenset(
    {
        "hi-IN", "bn-IN", "kn-IN", "ml-IN", "mr-IN", "od-IN", "pa-IN", "ta-IN", "te-IN", "en-IN",
        "gu-IN", "as-IN", "ur-IN", "ne-IN", "kok-IN", "ks-IN", "sd-IN", "sa-IN", "sat-IN",
        "mni-IN", "brx-IN", "mai-IN", "doi-IN",
    }
)  # fmt: skip

# Speech-to-text product bounds (owner-approved for voice input: English, Hindi, Odia only).
STT_MAX_SECONDS: Final = 30
STT_MAX_UPLOAD_BYTES: Final = 6 * 1024 * 1024
STT_MAX_SAMPLE_RATE_HZ: Final = 48_000
STT_MAX_CHANNELS: Final = 2
STT_MAX_TRANSCRIPT_CHARS: Final = 20_000  # PROPOSED
STT_MAX_RESPONSE_BYTES: Final = 256 * 1024  # PROPOSED

# Text-to-speech. Only approved voices and approved app locales, never arbitrary text.
TTS_MAX_CHARS: Final = 2_500  # verified REST limit; the product template cap is smaller
TTS_SAMPLE_RATE_HZ: Final = 22_050  # documented default, sent explicitly
TTS_MAX_DECODED_AUDIO_BYTES: Final = 8 * 1024 * 1024  # PROPOSED
TTS_MAX_RESPONSE_BYTES: Final = 12 * 1024 * 1024  # PROPOSED; base64 of the decoded cap plus JSON
#: The 37 documented Bulbul v3 speakers. Speakers do not carry across models.
TTS_V3_SPEAKERS: Final = frozenset(
    {
        "shubh", "aditya", "ritu", "priya", "neha", "rahul", "pooja", "rohan", "simran", "kavya",
        "amit", "dev", "ishita", "shreya", "ratan", "varun", "manan", "sumit", "roopa", "kabir",
        "aayan", "ashutosh", "advait", "anand", "tanya", "tarun", "sunny", "mani", "gokul",
        "vijay", "shruti", "suhani", "mohit", "kavitha", "rehan", "soham", "rupali",
    }
)  # fmt: skip
#: Only the documented default voice is approved for this product. Widening requires owner approval.
TTS_APPROVED_SPEAKERS: Final = frozenset({"shubh"})

# Language model. Reasoning is disabled explicitly with JSON null (never the string "null" and never
# omitted). Owner decision D-19-F. Null also changes the default temperature on sarvam-105b.
LLM_REASONING_EFFORT: Final = None
LLM_MAX_RESPONSE_BYTES: Final = 256 * 1024  # PROPOSED
LLM_MAX_CONTENT_CHARS: Final = 16_000  # PROPOSED

__all__ = [
    "AUTH_HEADER",
    "LLM_MODEL",
    "LLM_PATH",
    "PROVIDER_LANGUAGE",
    "SARVAM_BASE_URL",
    "STT_MODEL",
    "STT_PATH",
    "TTS_MODEL",
    "TTS_PATH",
    "AppLocale",
]
