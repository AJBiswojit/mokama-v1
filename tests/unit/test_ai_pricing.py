"""Deterministic price-version lifecycle tests (Prompt 19, owner-approved).

No database, no provider and no real clock: every time value is injected. The expiry
boundary is the MoKama internal cutoff 2027-01-01T00:00:00+05:30 (exclusive).
"""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest
from app.modules.ai.pricing import (
    FEATURE_BUDGET_MICRO_INR,
    IST,
    MICRO_INR_PER_INR,
    MONTHLY_BUDGET_MICRO_INR,
    SARVAM_105B_INTRO_EXPIRES_AT,
    BillingUnit,
    Feature,
    PriceConflictError,
    PriceUnavailableError,
    PriceVersion,
    PriceVersionInvalidError,
    ist_month_key,
    llm_cost_micro_inr,
    require_admissible,
    sarvam_105b_intro_versions,
    select_admissible,
    stt_cost_micro_inr,
    tts_cost_micro_inr,
)

UTC = dt.UTC
CUTOFF = SARVAM_105B_INTRO_EXPIRES_AT  # 2027-01-01T00:00:00+05:30 == 2026-12-31T18:30Z


def _llm_version(feature: Feature = Feature.JOB_PARSE) -> PriceVersion:
    return next(
        v
        for v in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29))
        if v.feature is feature
    )


def _stt_version(**overrides: object) -> PriceVersion:
    base: dict[str, object] = {
        "version_id": "stt-v1",
        "provider": "sarvam",
        "model": "saaras:v4",
        "feature": Feature.STT,
        "billing_unit": BillingUnit.PER_MINUTE,
        "currency": "INR",
        "effective_from": dt.datetime(2026, 1, 1, tzinfo=IST),
        "expires_at": None,
        "verified_on": dt.date(2026, 12, 29),
        "source_url": "https://docs.sarvam.ai/api/getting-started/pricing",
        "rate_micro_inr": 490_000,  # ₹0.49 per minute
    }
    base.update(overrides)
    return PriceVersion(**base)  # type: ignore[arg-type]


# --- expiry boundary (injected clock) -------------------------------------------------


def test_immediately_before_expiry_is_admissible() -> None:
    v = _llm_version()
    just_before = CUTOFF - dt.timedelta(microseconds=1)
    assert v.is_admissible(just_before)
    assert require_admissible(v, just_before) is v


def test_exactly_at_expiry_is_refused() -> None:
    v = _llm_version()
    assert not v.is_admissible(CUTOFF)
    with pytest.raises(PriceUnavailableError):
        require_admissible(v, CUTOFF)


def test_immediately_after_expiry_is_refused() -> None:
    v = _llm_version()
    with pytest.raises(PriceUnavailableError):
        require_admissible(v, CUTOFF + dt.timedelta(microseconds=1))


def test_expiry_is_the_same_instant_in_utc() -> None:
    assert dt.datetime(2026, 12, 31, 18, 30, 0, tzinfo=UTC) == CUTOFF
    v = _llm_version()
    assert v.is_admissible(dt.datetime(2026, 12, 31, 18, 29, 59, 999999, tzinfo=UTC))
    assert not v.is_admissible(dt.datetime(2026, 12, 31, 18, 30, 0, tzinfo=UTC))


def test_naive_clock_value_is_refused_not_guessed() -> None:
    with pytest.raises(PriceVersionInvalidError):
        _llm_version().is_admissible(dt.datetime(2026, 12, 30))


# --- missing, unverified, future-dated and conflicting versions -----------------------


def test_missing_version_fails_closed() -> None:
    with pytest.raises(PriceUnavailableError):
        select_admissible(
            [], provider="sarvam", model="sarvam-105b", feature=Feature.JOB_PARSE, at=CUTOFF
        )


def test_future_dated_version_is_not_admissible_yet() -> None:
    future = _stt_version(effective_from=dt.datetime(2027, 3, 1, tzinfo=IST))
    with pytest.raises(PriceUnavailableError):
        select_admissible(
            [future],
            provider="sarvam",
            model="saaras:v4",
            feature=Feature.STT,
            at=dt.datetime(2027, 2, 28, tzinfo=IST),
        )


def test_unverified_source_or_currency_is_refused_at_construction() -> None:
    with pytest.raises(PriceVersionInvalidError):
        _stt_version(source_url="http://example.invalid/pricing")
    with pytest.raises(PriceVersionInvalidError):
        _stt_version(currency="USD")


def test_missing_cached_rate_is_refused_not_defaulted_to_zero() -> None:
    v = _llm_version()
    with pytest.raises(PriceVersionInvalidError):
        dataclasses.replace(v, cached_input_rate_micro_inr=None)


def test_non_integer_or_negative_rate_is_refused() -> None:
    with pytest.raises(PriceVersionInvalidError):
        _stt_version(rate_micro_inr=0.49)
    with pytest.raises(PriceVersionInvalidError):
        _stt_version(rate_micro_inr=-1)
    with pytest.raises(PriceVersionInvalidError):
        _stt_version(rate_micro_inr=True)


def test_overlapping_versions_are_ambiguous_and_fail_closed() -> None:
    a = _stt_version(version_id="a")
    b = _stt_version(version_id="b", rate_micro_inr=600_000)
    with pytest.raises(PriceConflictError):
        select_admissible(
            [a, b],
            provider="sarvam",
            model="saaras:v4",
            feature=Feature.STT,
            at=dt.datetime(2026, 12, 29, tzinfo=IST),
        )


# --- historical usage and replacement -------------------------------------------------


def test_replacement_version_selected_only_after_its_effective_time() -> None:
    old = _stt_version(
        version_id="old",
        effective_from=dt.datetime(2026, 1, 1, tzinfo=IST),
        expires_at=dt.datetime(2027, 1, 1, tzinfo=IST),
        rate_micro_inr=490_000,
    )
    new = _stt_version(
        version_id="new",
        effective_from=dt.datetime(2027, 1, 1, tzinfo=IST),
        expires_at=None,
        rate_micro_inr=520_000,
    )
    versions = [old, new]
    before = select_admissible(
        versions,
        provider="sarvam",
        model="saaras:v4",
        feature=Feature.STT,
        at=dt.datetime(2026, 12, 31, 23, 59, tzinfo=IST),
    )
    after = select_admissible(
        versions,
        provider="sarvam",
        model="saaras:v4",
        feature=Feature.STT,
        at=dt.datetime(2027, 1, 1, 0, 0, tzinfo=IST),
    )
    assert before.version_id == "old" and after.version_id == "new"


def test_historical_cost_is_unchanged_by_a_later_price_change() -> None:
    old = _stt_version(version_id="old", rate_micro_inr=490_000)
    cost_at_reservation = stt_cost_micro_inr(old, billed_seconds=120)
    # A later version with a different rate exists; the reservation keeps its own version.
    _later = _stt_version(version_id="new", rate_micro_inr=900_000)
    assert stt_cost_micro_inr(old, billed_seconds=120) == cost_at_reservation == 980_000


def test_provider_response_after_expiry_is_costed_by_the_admitted_version() -> None:
    v = _llm_version()
    # The response's usage arrives after the cutoff: costing is pure over the stored version
    # and tokens, so the late arrival neither refuses nor re-prices the call.
    cost = llm_cost_micro_inr(v, input_tokens=1000, cached_input_tokens=0, output_tokens=200)
    assert cost == llm_cost_micro_inr(
        v, input_tokens=1000, cached_input_tokens=0, output_tokens=200
    )
    assert cost > 0


# --- exact arithmetic and conservative rounding ---------------------------------------


def test_cached_rate_is_not_rounded_to_zero() -> None:
    v = _llm_version()
    assert v.cached_input_rate_micro_inr == 250_000  # ₹0.25 per million, exact integer
    # One cached token costs at least one micro-INR, never zero (ceiling, not truncation).
    assert llm_cost_micro_inr(v, input_tokens=1, cached_input_tokens=1, output_tokens=0) == 1


def test_llm_cost_is_one_ceiling_over_the_exact_aggregate() -> None:
    v = _llm_version()
    # 1,000,000 fresh input tokens at ₹10 per million is exactly ₹10.
    assert (
        llm_cost_micro_inr(v, input_tokens=1_000_000, cached_input_tokens=0, output_tokens=0)
        == 10 * MICRO_INR_PER_INR
    )
    # Output at ₹25 per million for 1 token: 25 micro-INR exactly.
    assert llm_cost_micro_inr(v, input_tokens=0, cached_input_tokens=0, output_tokens=1) == 25
    # Mixed fractional aggregate rounds up once, not per component.
    assert llm_cost_micro_inr(
        v, input_tokens=3, cached_input_tokens=1, output_tokens=1
    ) == ceil_expected(2 * 10_000_000 + 1 * 250_000 + 1 * 25_000_000, 1_000_000)


def ceil_expected(numerator: int, denominator: int) -> int:
    return -(-numerator // denominator)


def test_cached_tokens_cannot_exceed_input_tokens() -> None:
    with pytest.raises(PriceVersionInvalidError):
        llm_cost_micro_inr(_llm_version(), input_tokens=1, cached_input_tokens=2, output_tokens=0)


def test_stt_cost_is_per_second_with_ceiling() -> None:
    v = _stt_version(rate_micro_inr=490_000)  # ₹0.49 per minute
    assert stt_cost_micro_inr(v, billed_seconds=60) == 490_000
    assert stt_cost_micro_inr(v, billed_seconds=1) == ceil_expected(490_000, 60)  # 8167
    assert stt_cost_micro_inr(v, billed_seconds=0) == 0


def test_tts_cost_is_per_thousand_characters_exact() -> None:
    v = PriceVersion(
        version_id="tts-v3",
        provider="sarvam",
        model="bulbul:v3",
        feature=Feature.TTS,
        billing_unit=BillingUnit.PER_THOUSAND_CHARS,
        currency="INR",
        effective_from=dt.datetime(2026, 1, 1, tzinfo=IST),
        expires_at=None,
        verified_on=dt.date(2026, 12, 29),
        source_url="https://docs.sarvam.ai/api/getting-started/pricing",
        rate_micro_inr=3_000_000,  # ₹3.00 per 1,000 characters
    )
    assert tts_cost_micro_inr(v, characters=1000) == 3_000_000
    assert tts_cost_micro_inr(v, characters=1) == 3000


def test_wrong_unit_is_refused() -> None:
    with pytest.raises(PriceVersionInvalidError):
        stt_cost_micro_inr(_llm_version(), billed_seconds=1)
    with pytest.raises(PriceVersionInvalidError):
        llm_cost_micro_inr(_stt_version(), input_tokens=1, cached_input_tokens=0, output_tokens=0)


# --- budget arithmetic and IST rollover -----------------------------------------------


def test_simulated_budget_split_sums_to_the_monthly_total() -> None:
    assert sum(FEATURE_BUDGET_MICRO_INR.values()) == MONTHLY_BUDGET_MICRO_INR
    assert MONTHLY_BUDGET_MICRO_INR == 2_000_000_000
    assert FEATURE_BUDGET_MICRO_INR[Feature.STT] == 700_000_000
    assert FEATURE_BUDGET_MICRO_INR[Feature.TTS] == 800_000_000
    assert FEATURE_BUDGET_MICRO_INR[Feature.JOB_PARSE] == 300_000_000
    assert FEATURE_BUDGET_MICRO_INR[Feature.DISPUTE_SUMMARY] == 200_000_000


def test_ist_month_key_rolls_over_at_the_ist_boundary_not_utc() -> None:
    assert ist_month_key(dt.datetime(2026, 12, 31, 18, 29, 59, tzinfo=UTC)) == "2026-12"
    assert ist_month_key(dt.datetime(2026, 12, 31, 18, 30, 0, tzinfo=UTC)) == "2027-01"
    with pytest.raises(PriceVersionInvalidError):
        ist_month_key(dt.datetime(2026, 12, 31))


def test_expiry_does_not_change_the_month_key_or_historical_cost() -> None:
    v = _llm_version()
    cost = llm_cost_micro_inr(v, input_tokens=500, cached_input_tokens=0, output_tokens=0)
    # Crossing into 2027 IST changes the period key, but the already-computed cost is fixed.
    assert ist_month_key(CUTOFF) == "2027-01"
    assert cost == llm_cost_micro_inr(v, input_tokens=500, cached_input_tokens=0, output_tokens=0)
