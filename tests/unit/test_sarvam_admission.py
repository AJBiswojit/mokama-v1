"""Admission for expenditure-bearing provider calls: kill switches and expired pricing.

Expiry uses the internal exclusive cutoff 2027-01-01T00:00:00+05:30. Clocks are injected.
"""

from __future__ import annotations

import datetime as dt

import pytest
from app.db.models.enums import AIFeature
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.gate import AIGate
from app.modules.ai.pricing import (
    IST,
    SARVAM_105B_INTRO_EXPIRES_AT,
    PriceVersion,
    sarvam_105b_intro_versions,
)
from app.modules.ai.sarvam.admission import assert_expenditure_allowed

EXPIRY = dt.datetime(2027, 1, 1, 0, 0, 0, tzinfo=IST)
ON = AIGate(enabled=True, disabled=frozenset())


def _price(feature: str = "job_parse") -> PriceVersion:
    versions = sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29))
    return next(v for v in versions if v.feature.value == feature)


def test_the_internal_cutoff_is_exclusive_and_exactly_as_approved() -> None:
    assert SARVAM_105B_INTRO_EXPIRES_AT == EXPIRY
    assert EXPIRY.isoformat() == "2027-01-01T00:00:00+05:30"


def test_admitted_one_microsecond_before_the_cutoff() -> None:
    price = _price()
    admitted = assert_expenditure_allowed(
        ON, AIFeature.JOB_PARSE, price, now=EXPIRY - dt.timedelta(microseconds=1)
    )
    assert admitted is price


def test_refused_at_the_cutoff_instant_itself() -> None:
    with pytest.raises(AIUnavailableError) as refused:
        assert_expenditure_allowed(ON, AIFeature.JOB_PARSE, _price(), now=EXPIRY)
    assert refused.value.details == {"reason": "price_unavailable"}


def test_expired_price_is_refused_for_every_later_instant_without_extension() -> None:
    price = _price()
    for later in (
        EXPIRY + dt.timedelta(seconds=1),
        dt.datetime(2027, 6, 1, tzinfo=IST),
        dt.datetime(2028, 1, 1, tzinfo=IST),
    ):
        with pytest.raises(AIUnavailableError):
            assert_expenditure_allowed(ON, AIFeature.JOB_PARSE, price, now=later)


def test_global_kill_switch_refuses_even_with_an_admissible_price() -> None:
    off = AIGate(enabled=False, disabled=frozenset())
    with pytest.raises(AIUnavailableError) as refused:
        assert_expenditure_allowed(
            off, AIFeature.JOB_PARSE, _price(), now=EXPIRY - dt.timedelta(days=1)
        )
    assert refused.value.details == {"reason": "ai_disabled"}


def test_feature_kill_switch_refuses_only_that_feature() -> None:
    switched = AIGate(enabled=True, disabled=frozenset({AIFeature.JOB_PARSE}))
    with pytest.raises(AIUnavailableError) as refused:
        assert_expenditure_allowed(
            switched, AIFeature.JOB_PARSE, _price(), now=EXPIRY - dt.timedelta(days=1)
        )
    assert refused.value.details == {"reason": "feature_disabled", "feature": "job_parse"}


def test_naive_clock_values_are_refused_not_guessed() -> None:
    from app.modules.ai.pricing import PriceVersionInvalidError

    with pytest.raises(PriceVersionInvalidError):
        assert_expenditure_allowed(ON, AIFeature.JOB_PARSE, _price(), now=dt.datetime(2026, 12, 29))
