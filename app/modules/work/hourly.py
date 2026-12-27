"""Prompt 16 hourly work state machine (Part E5, Part M5) and pure calculations.

This module performs no I/O. It defines:
- The binding E5 hourly session statuses and legal transitions.
- Exact ``ROUND_HALF_UP`` seconds-to-minutes conversion for a complete session
  elapsed duration (D-16-A), using ``Decimal`` / integer arithmetic only.
- Distinct time-accounting quantities so ``funded_minutes`` (available funded
  capacity) is never conflated with ``applicable_funded_payable_minutes``
  (``min(worked_minutes, funded_minutes)``).
- Cumulative-difference integer-paise split calculation so incremental
  allocations never drift from the authoritative rounded wage.
- Re-exported shared no-show cutoff/reminder helpers from ``honour.events``.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from app.modules.honour.events import (
    no_show_cutoff,
    no_show_policy_seconds,
    no_show_reminder_at,
)
from app.modules.payments.policy import hourly_amount

__all__ = [
    "ACTIVE_SESSION_STATES",
    "ARRIVAL_EARLY_MINUTES",
    "CLOCK_IN_AUTO_CONFIRM_MINUTES",
    "COMPLETABLE_SESSION_STATES",
    "LEGAL_TRANSITIONS",
    "PRE_CLOCK_IN_STATES",
    "TERMINAL_SESSION_STATES",
    "HourlyAccounting",
    "SessionTransitionError",
    "applicable_funded_payable_minutes",
    "can_transition",
    "clock_in_window_opens_at",
    "compute_hourly_accounting",
    "cumulative_split_paise",
    "elapsed_seconds",
    "hourly_amount",
    "is_terminal_session",
    "no_show_cutoff",
    "no_show_policy_seconds",
    "no_show_reminder_at",
    "require_transition",
    "round_worked_minutes",
]

ARRIVAL_EARLY_MINUTES: Final[int] = 60
CLOCK_IN_AUTO_CONFIRM_MINUTES: Final[int] = 30

PRE_CLOCK_IN_STATES: Final[frozenset[str]] = frozenset({"SCHEDULED", "ON_THE_WAY"})
ACTIVE_SESSION_STATES: Final[frozenset[str]] = frozenset(
    {"SCHEDULED", "ON_THE_WAY", "CLOCKED_IN", "CLOCKED_OUT"}
)
TERMINAL_SESSION_STATES: Final[frozenset[str]] = frozenset({"PAID", "NO_SHOW", "CANCELLED"})
COMPLETABLE_SESSION_STATES: Final[frozenset[str]] = TERMINAL_SESSION_STATES

#: Legal E5 state transitions.
LEGAL_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "SCHEDULED": frozenset({"ON_THE_WAY", "CLOCKED_IN", "NO_SHOW", "DISPUTED", "CANCELLED"}),
    "ON_THE_WAY": frozenset({"CLOCKED_IN", "NO_SHOW", "DISPUTED", "CANCELLED"}),
    "CLOCKED_IN": frozenset({"CLOCKED_OUT", "DISPUTED", "CANCELLED"}),
    "CLOCKED_OUT": frozenset({"APPROVED", "AUTO_APPROVED", "DISPUTED", "CANCELLED"}),
    "APPROVED": frozenset({"PAID", "DISPUTED", "CANCELLED"}),
    "AUTO_APPROVED": frozenset({"PAID", "DISPUTED", "CANCELLED"}),
    "NO_SHOW": frozenset({"DISPUTED", "CANCELLED"}),
    "DISPUTED": frozenset({"APPROVED", "PAID", "NO_SHOW", "CANCELLED"}),
    "PAID": frozenset(),
    "CANCELLED": frozenset(),
}


class SessionTransitionError(ValueError):
    """Raised when an invalid hourly session state transition is attempted."""

    def __init__(self, current: str, target: str) -> None:
        super().__init__(f"invalid hourly session transition: {current} -> {target}")
        self.current = current
        self.target = target


def can_transition(current: str, target: str) -> bool:
    return target in LEGAL_TRANSITIONS.get(current, frozenset())


def require_transition(current: str, target: str) -> None:
    if not can_transition(current, target):
        raise SessionTransitionError(current, target)


def is_terminal_session(status: str) -> bool:
    return status in TERMINAL_SESSION_STATES


def clock_in_window_opens_at(scheduled_start_at: dt.datetime) -> dt.datetime:
    """Earliest instant a worker may clock in (``start - 60m``)."""
    return scheduled_start_at - dt.timedelta(minutes=ARRIVAL_EARLY_MINUTES)


def elapsed_seconds(clock_in_at: dt.datetime, clock_out_at: dt.datetime) -> Decimal:
    """Exact elapsed duration in seconds using Decimal arithmetic (no float)."""
    delta = clock_out_at - clock_in_at
    total_us = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    return Decimal(total_us) / Decimal(1_000_000)


def round_worked_minutes(clock_in_at: dt.datetime, clock_out_at: dt.datetime) -> int:
    """Round complete session elapsed duration to whole minutes (ROUND_HALF_UP).

    Rejects zero or negative elapsed durations (D-16-A).
    """
    seconds = elapsed_seconds(clock_in_at, clock_out_at)
    if seconds <= 0:
        raise ValueError("clock_out_at must be strictly after clock_in_at")
    return int((seconds / Decimal(60)).to_integral_value(rounding=ROUND_HALF_UP))


def applicable_funded_payable_minutes(*, worked_minutes: int, funded_minutes: int) -> int:
    """Return ``min(worked_minutes, funded_minutes)`` without redefining ``funded_minutes``."""
    if worked_minutes < 0 or funded_minutes < 0:
        raise ValueError("minutes must be nonnegative")
    return min(worked_minutes, funded_minutes)


def cumulative_split_paise(
    *, rate_per_hour_paise: int, base_minutes: int, extra_minutes: int
) -> tuple[int, int]:
    """Split base and additional minutes without cumulative rounding drift.

    Example at 10_000 paise/hour:
    - 1 min = 167 paise
    - 3 min total = 500 paise
    Using cumulative difference guarantees ``base_paise + extra_paise == total_paise``.
    """
    if rate_per_hour_paise <= 0:
        raise ValueError("rate_per_hour_paise must be positive")
    if base_minutes < 0 or extra_minutes < 0:
        raise ValueError("minutes must be nonnegative")
    base_paise = hourly_amount(rate_per_hour_paise, base_minutes)
    total_paise = hourly_amount(rate_per_hour_paise, base_minutes + extra_minutes)
    return base_paise, total_paise - base_paise


@dataclass(frozen=True, slots=True)
class HourlyAccounting:
    """Logically distinct time-accounting and monetary quantities for one session."""

    scheduled_duration_minutes: int
    contracted_max_minutes: int
    originally_funded_minutes: int
    additional_authorized_minutes: int
    additional_confirmed_funded_minutes: int
    funded_minutes: int
    worked_minutes: int
    approved_minutes: int | None
    applicable_funded_payable_minutes: int
    outstanding_overage_minutes: int
    rate_per_hour_paise: int
    base_payable_paise: int
    overage_payable_paise: int
    total_earned_paise: int


def compute_hourly_accounting(
    *,
    scheduled_start_at: dt.datetime,
    scheduled_end_at: dt.datetime,
    contracted_max_minutes: int,
    originally_funded_minutes: int,
    worked_minutes: int,
    rate_per_hour_paise: int,
    additional_authorized_minutes: int = 0,
    additional_confirmed_funded_minutes: int = 0,
    approved_minutes: int | None = None,
) -> HourlyAccounting:
    """Derive separated time and monetary quantities for an hourly session."""
    if rate_per_hour_paise <= 0:
        raise ValueError("rate_per_hour_paise must be positive")
    if any(
        v < 0
        for v in (
            contracted_max_minutes,
            originally_funded_minutes,
            worked_minutes,
            additional_authorized_minutes,
            additional_confirmed_funded_minutes,
        )
    ):
        raise ValueError("minutes must be nonnegative")
    if approved_minutes is not None and approved_minutes < 0:
        raise ValueError("approved_minutes must be nonnegative")

    scheduled_minutes = int(
        (elapsed_seconds(scheduled_start_at, scheduled_end_at) / Decimal(60)).to_integral_value(
            rounding=ROUND_HALF_UP
        )
    )
    funded_capacity = originally_funded_minutes + additional_confirmed_funded_minutes
    effective_minutes = worked_minutes if approved_minutes is None else approved_minutes
    base_payable_min = applicable_funded_payable_minutes(
        worked_minutes=effective_minutes, funded_minutes=funded_capacity
    )
    overage_min = max(0, effective_minutes - funded_capacity)
    base_paise, overage_paise = cumulative_split_paise(
        rate_per_hour_paise=rate_per_hour_paise,
        base_minutes=base_payable_min,
        extra_minutes=overage_min,
    )
    return HourlyAccounting(
        scheduled_duration_minutes=scheduled_minutes,
        contracted_max_minutes=contracted_max_minutes,
        originally_funded_minutes=originally_funded_minutes,
        additional_authorized_minutes=additional_authorized_minutes,
        additional_confirmed_funded_minutes=additional_confirmed_funded_minutes,
        funded_minutes=funded_capacity,
        worked_minutes=worked_minutes,
        approved_minutes=approved_minutes,
        applicable_funded_payable_minutes=base_payable_min,
        outstanding_overage_minutes=overage_min,
        rate_per_hour_paise=rate_per_hour_paise,
        base_payable_paise=base_paise,
        overage_payable_paise=overage_paise,
        total_earned_paise=base_paise + overage_paise,
    )
