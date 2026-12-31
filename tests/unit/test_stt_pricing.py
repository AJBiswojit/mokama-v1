"""Speech-to-text pricing arithmetic (pure). Published rate: ₹0.49 per minute, billed per second."""

from __future__ import annotations

import datetime as dt

import pytest
from app.modules.ai.pricing import (
    IST,
    SARVAM_105B_INTRO_EXPIRES_AT,
    BillingUnit,
    Feature,
    PriceUnavailableError,
    PriceVersion,
    PriceVersionInvalidError,
    require_admissible,
    sarvam_105b_intro_versions,
    sarvam_saaras_v4_stt_versions,
    stt_cost_micro_inr,
)

VERIFIED = dt.date(2026, 12, 29)


@pytest.fixture
def stt() -> PriceVersion:
    (version,) = sarvam_saaras_v4_stt_versions(verified_on=VERIFIED)
    return version


def test_published_rate_is_490000_micro_inr_per_minute(stt: PriceVersion) -> None:
    assert stt.rate_micro_inr == 490_000
    assert stt.billing_unit is BillingUnit.PER_MINUTE
    assert stt.feature is Feature.STT
    assert stt.model == "saaras:v4"
    assert stt.source_url == "https://docs.sarvam.ai/api/getting-started/pricing"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (1, 8_167),  # ceil(490000 / 60) = 8166.67 -> 8167, never truncated to 8166
        (10, 81_667),  # ceil(4,900,000 / 60) = 81666.67 -> 81667
        (30, 245_000),  # exact: 30 * 490000 / 60
        (60, 490_000),
        (0, 0),
    ],
)
def test_per_second_charge_is_a_conservative_ceiling(
    stt: PriceVersion, seconds: int, expected: int
) -> None:
    assert stt_cost_micro_inr(stt, billed_seconds=seconds) == expected


def test_repeated_one_second_requests_never_cost_less_than_their_rounded_seconds(
    stt: PriceVersion,
) -> None:
    # Ten 1-second requests are billed as ten seconds, never as less than one request of 10 s.
    many = sum(stt_cost_micro_inr(stt, billed_seconds=1) for _ in range(10))
    assert many >= stt_cost_micro_inr(stt, billed_seconds=10)


def test_speech_price_has_no_invented_expiry_and_is_not_the_llm_window(stt: PriceVersion) -> None:
    # No provider expiry is invented. The only end is the D-19-J staleness boundary: 90 calendar
    # days after verification, at 00:00 IST. The price is admissible up to that instant only.
    assert stt.expires_at is None
    assert stt.is_admissible(dt.datetime(2027, 3, 28, 23, 59, 59, 999_999, tzinfo=IST))
    assert not stt.is_admissible(dt.datetime(2027, 3, 29, 0, 0, tzinfo=IST))
    assert not stt.is_admissible(dt.datetime(2027, 6, 1, tzinfo=IST))
    # The LLM introductory window is unrelated and still ends at its approved cutoff.
    llm = sarvam_105b_intro_versions(verified_on=VERIFIED)[0]
    assert llm.expires_at == SARVAM_105B_INTRO_EXPIRES_AT
    assert not llm.is_admissible(dt.datetime(2027, 1, 1, tzinfo=IST))


def test_speech_price_fails_closed_before_its_effective_date(stt: PriceVersion) -> None:
    before = dt.datetime(2026, 12, 28, 23, 59, tzinfo=IST)
    with pytest.raises(PriceUnavailableError):
        require_admissible(stt, before)


def test_naive_clock_values_are_refused(stt: PriceVersion) -> None:
    with pytest.raises(PriceVersionInvalidError):
        stt.is_admissible(dt.datetime(2026, 12, 29, 10, 0))
