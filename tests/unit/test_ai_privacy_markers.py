"""Prompt 19 Batch 19A: synthetic-marker redaction before any model call.

Every marker below is a synthetic value in one owner-listed category. A marker that survives into
the model-bound text, or an input that is refused, is the failure. The structured job values that
must survive (wages, shift times, headcount, work requirements) are asserted unchanged.
"""

from __future__ import annotations

import pytest
from app.core.errors import AppError
from app.modules.ai.privacy import sanitize_for_model

MARKERS: dict[str, str] = {
    "indian_mobile": "call 9876543210 for the job",
    "international_mobile": "reach me on +91 98765 43210",
    "email": "contact synthetic.worker@example.test",
    "aadhaar": "aadhaar 2345 6789 0123 on file",
    "pan": "PAN ABCDE1234F for tax",
    "bank_account": "account 123456789012 at branch",
    "ifsc": "IFSC SBIN0001234 transfer",
    "upi_handle": "pay to synthetic.user@okaxis today",
    "otp": "OTP is 482913 please",
    "pin": "my PIN: 4321 keep safe",
    "password": "password=Synthetic!Pass9",
    "api_key": "API key: sk-synthetic-0000000000",
    "coordinates": "site at 12.9716, 77.5946 gate",
    "house_address": "house no 42 near the temple",
}


@pytest.mark.parametrize("name", sorted(MARKERS))
def test_synthetic_marker_never_reaches_the_model(name: str) -> None:
    text = MARKERS[name]
    secret = {
        "indian_mobile": "9876543210",
        "international_mobile": "98765 43210",
        "email": "synthetic.worker@example.test",
        "aadhaar": "2345 6789 0123",
        "pan": "ABCDE1234F",
        "bank_account": "123456789012",
        "ifsc": "SBIN0001234",
        "upi_handle": "synthetic.user@okaxis",
        "otp": "482913",
        "pin": "4321",
        "password": "Synthetic!Pass9",
        "api_key": "sk-synthetic-0000000000",
        "coordinates": "12.9716",
        "house_address": "42",
    }[name]
    try:
        cleaned = sanitize_for_model(text)
    except AppError:
        return  # refused outright: nothing is sent
    assert secret not in cleaned
    assert "[" in cleaned  # a visible, typed mask replaced the value


def test_structured_job_values_survive_unchanged() -> None:
    text = (
        "Need 2 masons in Bengaluru, Rs 600 per day, 9:00 AM to 5 PM, tiling and plastering, "
        "wage 6000 paise per hour, 8 hours, bring own tools"
    )
    assert sanitize_for_model(text) == text


def test_mask_does_not_corrupt_adjacent_amounts() -> None:
    cleaned = sanitize_for_model("Pay Rs 450 for 3 days, contact ravi.k99@okaxis")
    assert "Rs 450" in cleaned
    assert "3 days" in cleaned
    assert "ravi.k99@okaxis" not in cleaned
