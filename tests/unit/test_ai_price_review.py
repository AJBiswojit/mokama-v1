"""Owner decision D-19-J: verification age, staleness, closures and the Sarvam-105B cutoff.

Pure logic: every instant is supplied explicitly. Nothing reads a clock.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

import pytest
from app.modules.ai.pricing import (
    IST,
    PRICE_MAX_VERIFICATION_AGE_DAYS,
    SARVAM_105B_INTRO_EXPIRES_AT,
    BillingUnit,
    Feature,
    PriceVersion,
    PriceVersionInvalidError,
    sarvam_105b_intro_versions,
    sarvam_saaras_v4_stt_versions,
    stale_at,
)

VERIFIED = dt.date(2026, 12, 29)
STALE = dt.datetime(2027, 3, 29, 0, 0, 0, tzinfo=IST)  # 90 calendar days after verified_on
ONE_US = dt.timedelta(microseconds=1)


def _stt(**overrides: Any) -> PriceVersion:
    version = sarvam_saaras_v4_stt_versions(verified_on=VERIFIED)[0]
    return dataclasses.replace(version, **overrides)


def test_policy_is_ninety_calendar_days_and_stale_is_midnight_ist() -> None:
    assert PRICE_MAX_VERIFICATION_AGE_DAYS == 90
    assert stale_at(VERIFIED) == STALE
    assert stale_at(VERIFIED).utcoffset() == dt.timedelta(hours=5, minutes=30)


def test_one_instant_before_the_stale_boundary_is_admissible() -> None:
    version = _stt()
    assert version.is_admissible(STALE - ONE_US)


def test_exactly_at_the_stale_boundary_is_refused() -> None:
    version = _stt()
    assert not version.is_admissible(STALE)


def test_one_instant_after_the_stale_boundary_is_refused() -> None:
    version = _stt()
    assert not version.is_admissible(STALE + ONE_US)


def test_stale_boundary_is_the_same_instant_in_utc() -> None:
    version = _stt()
    utc_instant = dt.datetime(2027, 3, 28, 18, 30, tzinfo=dt.UTC)  # 2027-03-29 00:00 IST
    assert utc_instant == STALE
    assert not version.is_admissible(utc_instant)
    assert version.is_admissible(utc_instant - ONE_US)


def test_earlier_explicit_expiry_wins_over_the_stale_boundary() -> None:
    intro = sarvam_105b_intro_versions(verified_on=VERIFIED)[0]
    assert intro.effective_end() == SARVAM_105B_INTRO_EXPIRES_AT
    assert intro.is_admissible(SARVAM_105B_INTRO_EXPIRES_AT - ONE_US)
    assert not intro.is_admissible(SARVAM_105B_INTRO_EXPIRES_AT)


def test_stale_boundary_wins_over_a_later_explicit_expiry() -> None:
    later = _stt(expires_at=dt.datetime(2027, 12, 31, tzinfo=IST))
    assert later.effective_end() == STALE
    assert not later.is_admissible(STALE)


def test_intro_cutoff_is_preserved_and_no_replacement_is_invented() -> None:
    assert dt.datetime(2027, 1, 1, 0, 0, tzinfo=IST) == SARVAM_105B_INTRO_EXPIRES_AT
    # Only the verified introductory versions exist; no 2027 replacement rate is defined.
    intro = sarvam_105b_intro_versions(verified_on=VERIFIED)
    assert {v.feature for v in intro} == {Feature.JOB_PARSE, Feature.DISPUTE_SUMMARY}
    assert all(v.effective_end() <= SARVAM_105B_INTRO_EXPIRES_AT for v in intro)


def test_future_verification_is_not_admissible_before_its_ist_day() -> None:
    later_verified = _stt(verified_on=dt.date(2027, 1, 5))
    assert not later_verified.is_admissible(dt.datetime(2027, 1, 4, 23, 59, tzinfo=IST))
    assert later_verified.is_admissible(dt.datetime(2027, 1, 5, 0, 0, tzinfo=IST))


def test_closure_shortens_the_window_and_can_never_extend_it() -> None:
    closure = dt.datetime(2027, 2, 1, 10, 0, tzinfo=IST)
    closed = _stt(effective_until=closure)
    assert closed.effective_end() == closure
    assert closed.is_admissible(closure - ONE_US)
    assert not closed.is_admissible(closure)
    # A closure after the stale boundary has no effect: the earlier end still wins.
    late = _stt(effective_until=STALE + dt.timedelta(days=30))
    assert late.effective_end() == STALE


def test_closure_must_end_after_the_version_starts() -> None:
    start = sarvam_saaras_v4_stt_versions(verified_on=VERIFIED)[0].effective_from
    with pytest.raises(PriceVersionInvalidError):
        _stt(effective_until=start)


def test_naive_clock_values_are_refused() -> None:
    with pytest.raises(PriceVersionInvalidError):
        _stt().is_admissible(dt.datetime(2026, 12, 30))


def test_stt_version_keeps_its_unit_and_currency() -> None:
    version = sarvam_saaras_v4_stt_versions(verified_on=VERIFIED)[0]
    assert version.billing_unit is BillingUnit.PER_MINUTE
    assert version.currency == "INR"
