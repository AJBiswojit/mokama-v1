"""Shared phone masking: unprefixed Indian mobile formats, with ordinary values preserved.

Synthetic markers only. Every number here is invented; none is a real subscriber.
"""

from __future__ import annotations

import pytest
from app.core.redaction import mask_phone_in_text

pytestmark = pytest.mark.unit

MOBILE_FORMS = [
    "+919876543210",
    "+91 98765 43210",
    "+91-98765-43210",
    "91 98765 43210",
    "098765 43210",
    "09876543210",
    "9876543210",
]


@pytest.mark.parametrize("form", MOBILE_FORMS)
def test_every_supported_mobile_form_is_masked(form: str) -> None:
    masked = mask_phone_in_text(f"worker contact {form} for the site")
    assert "98765" not in masked and "43210" not in masked
    assert masked.endswith("10 for the site")


def test_masked_output_keeps_the_existing_plus_format() -> None:
    assert mask_phone_in_text("+919876543210") == "+91********10"


def test_bare_mobile_inside_a_sentence_is_masked() -> None:
    assert mask_phone_in_text("call 9876543210 now") == "call ********10 now"


@pytest.mark.parametrize(
    "ordinary",
    [
        "2026-12-29 10:00",
        "₹600 per day",
        "10 hours",
        "1234567890",
        "JOB-2026-000123",
        "987654321012",
        "123456789012",
        "duration 45 minutes",
        "headcount 12",
    ],
)
def test_ordinary_values_are_not_masked(ordinary: str) -> None:
    assert mask_phone_in_text(ordinary) == ordinary


def test_longer_digit_runs_are_never_partially_masked() -> None:
    # A 12-digit id starting with a mobile prefix must survive untouched.
    assert mask_phone_in_text("ref 987654321012 ok") == "ref 987654321012 ok"


def test_masking_is_idempotent() -> None:
    once = mask_phone_in_text("call 9876543210 or +91 98765 43210")
    assert mask_phone_in_text(once) == once


def test_integer_money_fields_are_never_masked_by_the_log_redactor() -> None:
    """Section 4 (Prompt 19): stricter free-text masking must not alter structured amounts.

    Money is stored and passed as integers (paise, micro-INR). The redactor only rewrites
    strings, so a phone-shaped integer amount reaches the log unchanged while free text in the
    same event is still masked.
    """
    from app.core.redaction import redact_event_dict

    event = {
        "event": "ledger_snapshot",
        "wage_paise": 9800000000,
        "reserved_micro_inr": 9876543210,
        "note": "worker called from 9876543210",
    }
    redacted = redact_event_dict(dict(event))
    assert redacted["wage_paise"] == 9800000000
    assert redacted["reserved_micro_inr"] == 9876543210
    assert isinstance(redacted["wage_paise"], int)
    assert "9876543210" not in str(redacted["note"])
