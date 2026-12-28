"""Prompt 16 hourly work state machine (Part E5, Part M5) and pure calculations.

This module performs no I/O. It defines:

- The binding E5 hourly session statuses and legal transitions.
- Exact ``ROUND_HALF_UP`` seconds-to-minutes conversion for a complete session
  elapsed duration (D-16-A), using ``Decimal`` / integer arithmetic only.
- Distinct time-accounting quantities so ``funded_minutes`` (available funded
  capacity) is never conflated with ``applicable_funded_payable_minutes``
  (``min(worked_minutes, funded_minutes)``).
- The O3A payable-commencement rule: ordinary payable work starts at
  ``max(scheduled_start_at, clock_in_at)`` while the full recorded attendance
  is preserved verbatim for evidence.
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
from app.modules.work.state import ARRIVAL_EARLY_MINUTES

__all__ = [
    "ACTIVE_SESSION_STATES",
    "APPROVAL_TIMER_TYPES",
    "ARRIVAL_EARLY_MINUTES",
    "CLOCK_IN_AUTO_CONFIRM_MINUTES",
    "CLOCK_OUT_OVERDUE_HOURS",
    "COMPLETABLE_SESSION_STATES",
    "LEGAL_TRANSITIONS",
    "PRE_CLOCK_IN_STATES",
    "SESSION_TIMER_TYPES",
    "TERMINAL_SESSION_STATES",
    "HourlyAccounting",
    "SessionTransitionError",
    "applicable_funded_payable_minutes",
    "approved_base_minutes",
    "can_transition",
    "clock_in_window_opens_at",
    "compute_hourly_accounting",
    "cumulative_split_paise",
    "early_arrival_seconds",
    "elapsed_seconds",
    "hourly_amount",
    "is_terminal_session",
    "no_show_cutoff",
    "no_show_policy_seconds",
    "no_show_reminder_at",
    "payable_commencement",
    "payable_seconds",
    "require_transition",
    "round_minutes",
    "round_worked_minutes",
    "zero_rounded_review_required",
]

#: Auto-confirm window for employer clock-in confirmation (E11, M5 marker).
CLOCK_IN_AUTO_CONFIRM_MINUTES: Final[int] = 30

#: Hours after the scheduled shift end before a missing clock-out escalates
#: (manifest ``HOURLY_CLOCK_OUT_OVERDUE`` = "shift_end + 24 hours"). One
#: constant, used by both the scheduler wiring and the handler deadline (D-18).
CLOCK_OUT_OVERDUE_HOURS: Final[int] = 24

#: Sessions before any clock-in was recorded.
PRE_CLOCK_IN_STATES: Final[frozenset[str]] = frozenset({"SCHEDULED", "ON_THE_WAY"})
#: Sessions that can still move through the attendance flow.
ACTIVE_SESSION_STATES: Final[frozenset[str]] = frozenset(
    {"SCHEDULED", "ON_THE_WAY", "CLOCKED_IN", "CLOCKED_OUT"}
)
#: Terminal session states for job-completion derivation. ``APPROVED`` and
#: ``AUTO_APPROVED`` are deliberately excluded: approval is not settlement.
TERMINAL_SESSION_STATES: Final[frozenset[str]] = frozenset({"PAID", "NO_SHOW", "CANCELLED"})
COMPLETABLE_SESSION_STATES: Final[frozenset[str]] = TERMINAL_SESSION_STATES

#: Timers cancelled whenever an hourly unit leaves the attendance flow.
SESSION_TIMER_TYPES: Final[tuple[str, ...]] = (
    "ARRIVAL_AUTO_CONFIRM",
    "NO_SHOW_REMINDER",
    "NO_SHOW_DECLARE",
    "SESSION_REMINDER",
    "HOURLY_CLOCK_OUT_OVERDUE",
    "APPROVAL_REMINDER_12H",
    "APPROVAL_REMINDER_22H",
    "AUTO_APPROVE",
    "NO_SHOW_DECISION_EXPIRE",
)
#: Timer subset that exists only between clock-out and approval.
APPROVAL_TIMER_TYPES: Final[tuple[str, ...]] = (
    "APPROVAL_REMINDER_12H",
    "APPROVAL_REMINDER_22H",
    "AUTO_APPROVE",
)

#: Legal E5 state transitions.
#:
#: ``CLOCKED_OUT``/``APPROVED``/``AUTO_APPROVED`` deliberately have no
#: ``CANCELLED`` edge: cancelling a session that already recorded work would
#: erase an earned obligation (O6, M5). Only pre-clock-out units may be
#: cancelled, and ``PAID`` is terminal.
LEGAL_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "SCHEDULED": frozenset({"ON_THE_WAY", "CLOCKED_IN", "NO_SHOW", "DISPUTED", "CANCELLED"}),
    "ON_THE_WAY": frozenset({"CLOCKED_IN", "NO_SHOW", "DISPUTED", "CANCELLED"}),
    "CLOCKED_IN": frozenset({"CLOCKED_OUT", "DISPUTED", "CANCELLED"}),
    "CLOCKED_OUT": frozenset({"APPROVED", "AUTO_APPROVED", "DISPUTED"}),
    "APPROVED": frozenset({"PAID", "DISPUTED"}),
    "AUTO_APPROVED": frozenset({"PAID", "DISPUTED"}),
    "NO_SHOW": frozenset({"DISPUTED", "CANCELLED"}),
    # Prompt 17: DISPUTED also restores the exact pre-dispute attendance state
    # recorded at raise time (see disputes.service._restore_unit); PAID stays
    # reachable only through provider-confirmed settlement, never directly.
    "DISPUTED": frozenset(
        {
            "SCHEDULED",
            "ON_THE_WAY",
            "CLOCKED_IN",
            "CLOCKED_OUT",
            "APPROVED",
            "AUTO_APPROVED",
            "PAID",
            "NO_SHOW",
            "CANCELLED",
        }
    ),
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


def elapsed_seconds(start: dt.datetime, end: dt.datetime) -> Decimal:
    """Exact elapsed duration in seconds using Decimal arithmetic (no float)."""
    delta = end - start
    total_us = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    return Decimal(total_us) / Decimal(1_000_000)


def round_minutes(seconds: Decimal) -> int:
    """``ROUND_HALF_UP`` whole minutes for a non-negative duration (D-16-A)."""
    if seconds < 0:
        raise ValueError("duration must be nonnegative")
    return int((seconds / Decimal(60)).to_integral_value(rounding=ROUND_HALF_UP))


def round_worked_minutes(clock_in_at: dt.datetime, clock_out_at: dt.datetime) -> int:
    """Round complete session elapsed duration to whole minutes (ROUND_HALF_UP).

    Rejects zero or negative elapsed durations as an ordinary completion
    (D-16-A). A positive duration below thirty seconds legitimately rounds to
    zero and is handled by the caller's review-required path, never as a
    forfeiture.
    """
    seconds = elapsed_seconds(clock_in_at, clock_out_at)
    if seconds <= 0:
        raise ValueError("clock_out_at must be strictly after clock_in_at")
    return round_minutes(seconds)


def payable_commencement(scheduled_start_at: dt.datetime, clock_in_at: dt.datetime) -> dt.datetime:
    """O3A ordinary payable commencement: ``max(scheduled_start_at, clock_in_at)``.

    Early presence is preserved as evidence (see :func:`early_arrival_seconds`)
    but does not by itself establish authorized earlier payable work.
    """
    return max(scheduled_start_at, clock_in_at)


def payable_seconds(
    scheduled_start_at: dt.datetime, clock_in_at: dt.datetime, clock_out_at: dt.datetime
) -> Decimal:
    start = payable_commencement(scheduled_start_at, clock_in_at)
    if clock_out_at <= start:
        return Decimal(0)
    return elapsed_seconds(start, clock_out_at)


def early_arrival_seconds(scheduled_start_at: dt.datetime, clock_in_at: dt.datetime) -> Decimal:
    """Seconds recorded before the scheduled start (preserved, not auto-paid)."""
    if clock_in_at >= scheduled_start_at:
        return Decimal(0)
    return elapsed_seconds(clock_in_at, scheduled_start_at)


def applicable_funded_payable_minutes(*, worked_minutes: int, funded_minutes: int) -> int:
    """Return ``min(worked_minutes, funded_minutes)`` without redefining ``funded_minutes``."""
    if worked_minutes < 0 or funded_minutes < 0:
        raise ValueError("minutes must be nonnegative")
    return min(worked_minutes, funded_minutes)


def approved_base_minutes(*, payable_minutes: int, contracted_max_minutes: int) -> int:
    """O7A upper bound for ordinary approved base minutes.

    ``min(payable_minutes, contracted_max_minutes)`` — approval can never
    exceed recorded payable work nor the contracted maximum. Additional
    legitimate minutes stay independently identifiable in
    ``approved_additional_minutes`` and are never capped by this helper.
    """
    if payable_minutes < 0 or contracted_max_minutes < 0:
        raise ValueError("minutes must be nonnegative")
    return min(payable_minutes, contracted_max_minutes)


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


def zero_rounded_review_required(*, worked_minutes: int, recorded_seconds: Decimal) -> bool:
    """A materially positive session that rounded to zero minutes (D-16-A/D-16).

    Such a session must be preserved for review rather than silently paid,
    forfeited or auto-approved.
    """
    return recorded_seconds > 0 and worked_minutes == 0


@dataclass(frozen=True, slots=True)
class HourlyAccounting:
    """Logically distinct time-accounting and monetary quantities for one session.

    Every quantity the binding contracts require to stay separate is a field
    here: exact recorded duration, rounded attendance minutes, O3A payable
    minutes, contracted maximum, original funded capacity, additional
    confirmed funding, approved base/additional minutes, unresolved overage
    and the settled-principal split.
    """

    recorded_seconds: Decimal
    early_arrival_seconds: Decimal
    scheduled_duration_minutes: int
    contracted_max_minutes: int
    originally_funded_minutes: int
    additional_authorized_minutes: int
    additional_confirmed_funded_minutes: int
    funded_minutes: int
    worked_minutes: int
    payable_minutes: int
    zero_rounded_review: bool
    approved_minutes: int | None
    approved_additional_minutes: int | None
    applicable_funded_payable_minutes: int
    additional_payable_minutes: int
    outstanding_overage_minutes: int
    rate_per_hour_paise: int
    base_payable_paise: int
    additional_payable_paise: int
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
    clock_in_at: dt.datetime | None = None,
    clock_out_at: dt.datetime | None = None,
    additional_authorized_minutes: int = 0,
    additional_confirmed_funded_minutes: int = 0,
    approved_minutes: int | None = None,
    approved_additional_minutes: int | None = None,
) -> HourlyAccounting:
    """Derive separated time and monetary quantities for an hourly session.

    ``worked_minutes`` is the rounded **attendance** record. When the clock
    timestamps are supplied the O3A payable window is also derived, so a
    worker who clocks in 30 minutes early is paid from the scheduled start
    while the earlier presence is retained as evidence.
    """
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
    if approved_additional_minutes is not None and approved_additional_minutes < 0:
        raise ValueError("approved_additional_minutes must be nonnegative")

    scheduled_minutes = round_minutes(elapsed_seconds(scheduled_start_at, scheduled_end_at))
    if clock_in_at is not None and clock_out_at is not None:
        recorded = elapsed_seconds(clock_in_at, clock_out_at)
        payable_min = round_minutes(payable_seconds(scheduled_start_at, clock_in_at, clock_out_at))
        early = early_arrival_seconds(scheduled_start_at, clock_in_at)
    else:
        recorded = Decimal(worked_minutes * 60)
        payable_min = worked_minutes
        early = Decimal(0)

    funded_capacity = originally_funded_minutes + additional_confirmed_funded_minutes
    effective_minutes = payable_min if approved_minutes is None else approved_minutes
    covered_minutes = applicable_funded_payable_minutes(
        worked_minutes=effective_minutes, funded_minutes=funded_capacity
    )
    # Minutes released from the immutable original base tranche.
    base_from_original = min(covered_minutes, originally_funded_minutes)
    base_paise = hourly_amount(rate_per_hour_paise, base_from_original)
    # Minutes released from occurrence-specific additional-hours top-ups.
    additional_minutes = max(0, covered_minutes - originally_funded_minutes)
    covered_paise = hourly_amount(rate_per_hour_paise, covered_minutes)
    additional_paise = covered_paise - base_paise
    # Earned but still unfunded: a binding outstanding obligation, never
    # silently discarded and never capped away (O6/O7A).
    overage_min = max(0, effective_minutes - funded_capacity)
    earned_paise = hourly_amount(rate_per_hour_paise, effective_minutes)
    overage_paise = earned_paise - covered_paise
    return HourlyAccounting(
        recorded_seconds=recorded,
        early_arrival_seconds=early,
        scheduled_duration_minutes=scheduled_minutes,
        contracted_max_minutes=contracted_max_minutes,
        originally_funded_minutes=originally_funded_minutes,
        additional_authorized_minutes=additional_authorized_minutes,
        additional_confirmed_funded_minutes=additional_confirmed_funded_minutes,
        funded_minutes=funded_capacity,
        worked_minutes=worked_minutes,
        payable_minutes=payable_min,
        zero_rounded_review=zero_rounded_review_required(
            worked_minutes=worked_minutes, recorded_seconds=recorded
        ),
        approved_minutes=approved_minutes,
        approved_additional_minutes=approved_additional_minutes,
        applicable_funded_payable_minutes=covered_minutes,
        additional_payable_minutes=additional_minutes,
        outstanding_overage_minutes=overage_min,
        rate_per_hour_paise=rate_per_hour_paise,
        base_payable_paise=base_paise,
        additional_payable_paise=additional_paise,
        overage_payable_paise=overage_paise,
        total_earned_paise=base_paise + additional_paise + overage_paise,
    )
