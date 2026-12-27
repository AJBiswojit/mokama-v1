"""Unit tests for Prompt 16 hourly state machine, rounding, and wage math."""

from __future__ import annotations

import datetime as dt

import pytest
from app.modules.work.hourly import (
    SessionTransitionError,
    applicable_funded_payable_minutes,
    can_transition,
    compute_hourly_accounting,
    cumulative_split_paise,
    hourly_amount,
    require_transition,
    round_worked_minutes,
)

UTC = dt.UTC
BASE = dt.datetime(2026, 12, 27, 9, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("seconds", "expected_minutes"),
    [
        (29, 0),
        (30, 1),
        (59, 1),
        (60, 1),
        (89, 1),
        (90, 2),
        (59 * 60 + 30, 60),
        (60 * 60 + 30, 61),
    ],
)
def test_round_worked_minutes_boundaries(seconds: int, expected_minutes: int) -> None:
    out = BASE + dt.timedelta(seconds=seconds)
    assert round_worked_minutes(BASE, out) == expected_minutes


def test_round_worked_minutes_rejects_zero_and_negative() -> None:
    with pytest.raises(ValueError, match="strictly after"):
        round_worked_minutes(BASE, BASE)
    with pytest.raises(ValueError, match="strictly after"):
        round_worked_minutes(BASE, BASE - dt.timedelta(seconds=1))


@pytest.mark.parametrize(
    ("minutes", "rate", "expected_paise"),
    [
        (0, 10_000, 0),
        (1, 10_000, 167),
        (15, 10_000, 2_500),
        (30, 10_000, 5_000),
        (59, 10_000, 9_833),
        (60, 10_000, 10_000),
        (61, 10_000, 10_167),
        (1, 30, 1),  # exact half-paise 30/60 = 0.5 -> ROUND_HALF_UP = 1
        (1, 300, 5),
        (240, 10_000, 40_000),
    ],
)
def test_hourly_wage_rounding_table(minutes: int, rate: int, expected_paise: int) -> None:
    assert hourly_amount(rate, minutes) == expected_paise


def test_cumulative_split_prevents_rounding_drift() -> None:
    # At 10_000 paise/hour: 1 min = 167, 3 min total = 500 (not 501).
    base, extra = cumulative_split_paise(
        rate_per_hour_paise=10_000, base_minutes=1, extra_minutes=2
    )
    assert base == 167
    assert extra == 333
    assert base + extra == hourly_amount(10_000, 3) == 500


def test_accounting_separates_funded_capacity_from_payable_and_overage() -> None:
    acc = compute_hourly_accounting(
        scheduled_start_at=BASE,
        scheduled_end_at=BASE + dt.timedelta(hours=4),
        contracted_max_minutes=240,
        originally_funded_minutes=240,
        worked_minutes=241,
        rate_per_hour_paise=10_000,
    )
    assert acc.funded_minutes == 240
    assert acc.applicable_funded_payable_minutes == 240
    assert acc.outstanding_overage_minutes == 1
    assert acc.base_payable_paise == 40_000
    assert acc.overage_payable_paise == 167
    assert acc.total_earned_paise == 40_167


def test_applicable_funded_payable_minutes_rejects_negative() -> None:
    with pytest.raises(ValueError, match="nonnegative"):
        applicable_funded_payable_minutes(worked_minutes=-1, funded_minutes=60)


def test_state_transitions() -> None:
    assert can_transition("SCHEDULED", "ON_THE_WAY")
    assert can_transition("SCHEDULED", "CLOCKED_IN")
    assert can_transition("ON_THE_WAY", "CLOCKED_IN")
    assert can_transition("CLOCKED_IN", "CLOCKED_OUT")
    assert can_transition("CLOCKED_OUT", "APPROVED")
    assert can_transition("CLOCKED_OUT", "AUTO_APPROVED")
    assert can_transition("APPROVED", "PAID")
    assert not can_transition("SCHEDULED", "CLOCKED_OUT")
    assert not can_transition("CLOCKED_IN", "CLOCKED_IN")
    assert not can_transition("PAID", "CANCELLED")
    with pytest.raises(SessionTransitionError):
        require_transition("SCHEDULED", "CLOCKED_OUT")
