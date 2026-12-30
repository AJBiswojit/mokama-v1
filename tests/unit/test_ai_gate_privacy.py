"""Prompt 19 kill switches, pre-model sanitisation and strict typed outputs. No I/O."""

from __future__ import annotations

import pytest
from app.core.errors import ValidationFailed
from app.db.models.enums import AIFeature
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.gate import AIGate
from app.modules.ai.outputs import AIRiskFlag, parse_strict
from app.modules.ai.privacy import sanitize_for_model

pytestmark = pytest.mark.unit


def test_ai_is_off_by_default_and_fails_closed() -> None:
    gate = AIGate.from_settings(ai_enabled=False, ai_disabled_features="")
    for feature in AIFeature:
        assert not gate.is_open(feature)
        with pytest.raises(AIUnavailableError) as exc:
            gate.require(feature)
        assert exc.value.details["reason"] == "ai_disabled"
        assert exc.value.http_status == 503


def test_feature_kill_switch_disables_one_feature_only() -> None:
    gate = AIGate.from_settings(ai_enabled=True, ai_disabled_features="tts, stt")
    assert gate.is_open(AIFeature.JOB_PARSE)
    with pytest.raises(AIUnavailableError) as exc:
        gate.require(AIFeature.TTS)
    assert exc.value.details == {"reason": "feature_disabled", "feature": "tts"}


def test_unknown_kill_switch_name_fails_at_startup() -> None:
    with pytest.raises(ValueError):
        AIGate.from_settings(ai_enabled=True, ai_disabled_features="tts,bogus")


@pytest.mark.parametrize(
    "text",
    [
        "Call me on +91 98765 43210 about the job",
        "Call 9876543210 tomorrow",
        "Send to 098765 43210",
        "Aadhaar 1234 5678 9012 in the file",
        "Account 123456789012 for payment",
        "PAN ABCDE1234F on record",
        "IFSC SBIN0001234 branch",
        "see https://storage.example.com/x?X-Amz-Signature=abc",
        "mail worker@example.com",
    ],
)
def test_sensitive_content_is_refused_or_masked(text: str) -> None:
    try:
        cleaned = sanitize_for_model(text)
    except ValidationFailed:
        return
    for leaked in ("98765", "1234 5678", "123456789012", "ABCDE1234F", "SBIN0001234", "http"):
        assert leaked not in cleaned
    assert "@" not in cleaned


def test_safe_job_text_passes_unchanged() -> None:
    text = "Need two helpers for loading at Whitefield, 8 hours, ₹600 per day."
    assert sanitize_for_model(text) == text


def test_exif_hint_is_refused() -> None:
    with pytest.raises(ValidationFailed):
        sanitize_for_model("GPS: 12.97, 77.59 from the photo")


def test_oversized_or_non_string_input_is_refused() -> None:
    with pytest.raises(ValidationFailed):
        sanitize_for_model("a" * 4001)
    with pytest.raises(ValidationFailed):
        sanitize_for_model(123)  # type: ignore[arg-type]


def test_strict_flag_parsing_accepts_only_the_declared_shape() -> None:
    ok = parse_strict(AIRiskFlag, '{"flag": "needs_review", "reason_code": "missing_date"}')
    assert isinstance(ok, AIRiskFlag)
    assert ok.review_only is True


@pytest.mark.parametrize(
    "raw",
    [
        '{"flag": "needs_review", "reason_code": "x", "action": "suspend"}',
        '{"flag": "needs_review", "reason_code": "x", "review_only": false}',
        '{"flag": "suspend_worker", "reason_code": "x"}',
        '{"flag": "needs_review", "reason_code": "Bad Code"}',
        '{"flag": "needs_review"}',
        "not json",
        '{"flag": "needs_review", "reason_code": 5}',
    ],
)
def test_strict_parsing_never_repairs_output(raw: str) -> None:
    with pytest.raises(ValidationFailed):
        parse_strict(AIRiskFlag, raw)
