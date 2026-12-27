"""Prompt 15 per-day work state machine (Part E4) and shared window rules.

This module is the *policy surface* for daily execution: the legal day
statuses, the single no-show cutoff calculation, arrival/finish windows, and
the terminal sets the completion cascade uses. It performs no I/O. Business
transitions live in :mod:`app.modules.work.lifecycle`; HTTP authorization in
:mod:`app.modules.work.service`; scheduler entry points in
:mod:`app.modules.work.handlers`.

Binding rules implemented here (Part M M5, Part E4):

* arrival window opens 60 minutes before the scheduled start;
* finish window opens 60 minutes before the scheduled end (early finish is a
  mutual-agreement/support path, not a self-service tap);
* the no-show cutoff is ``min(start + declare_after, end)`` and the reminder
  ``min(start + reminder_after, cutoff - 15m)``, shared with the Honour
  engine (:func:`app.modules.honour.events.no_show_cutoff`,
  :func:`app.modules.honour.events.no_show_reminder_at`) — one calculation
  fed by the immutable booking-policy snapshot (defaults 4h/2h for
  historical snapshots), never a live setting, so HTTP, scheduler and
  Honour can never disagree about when a no-show may be declared;
* a day is terminal for completion derivation only in
  ``PAID / ABSENT / NO_SHOW / CANCELLED`` — ``DISPUTED`` blocks completion
  until Prompt 17 resolves it.
"""

from __future__ import annotations

import datetime as dt
import math
import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from app.modules.honour.events import (
    no_show_cutoff,
    no_show_policy_seconds,
    no_show_reminder_at,
)

#: Re-exported so work-module callers have one import surface for the cutoff.
__all__ = [
    "ACTIVE_DAY_STATES",
    "ARRIVAL_EARLY_MINUTES",
    "COMPLETABLE_DAY_STATES",
    "FINISH_EARLY_MINUTES",
    "PRE_FINISH_DAY_STATES",
    "TERMINAL_DAY_STATES",
    "arrival_window_opens_at",
    "due_paise",
    "finish_window_opens_at",
    "haversine_distance_m",
    "is_terminal",
    "no_show_cutoff",
    "no_show_policy_seconds",
    "no_show_reminder_at",
]

#: Arrival may be recorded from this many minutes before the scheduled start.
ARRIVAL_EARLY_MINUTES: Final[int] = 60
#: Finish may be recorded from this many minutes before the scheduled end.
FINISH_EARLY_MINUTES: Final[int] = 60

#: Days that can still move through the attendance flow.
ACTIVE_DAY_STATES: Final[frozenset[str]] = frozenset(
    {"SCHEDULED", "WORKER_ARRIVED", "ARRIVAL_CONFIRMED", "WORK_FINISHED"}
)
#: Days before any finish was recorded.
PRE_FINISH_DAY_STATES: Final[frozenset[str]] = frozenset(
    {"SCHEDULED", "UNFUNDED", "WORKER_ARRIVED", "ARRIVAL_CONFIRMED"}
)
#: Terminal day states for job-completion derivation (Prompt 15 point 6).
TERMINAL_DAY_STATES: Final[frozenset[str]] = frozenset({"PAID", "ABSENT", "NO_SHOW", "CANCELLED"})
#: States from which completion may be derived once every unit is terminal.
COMPLETABLE_DAY_STATES: Final[frozenset[str]] = TERMINAL_DAY_STATES


def arrival_window_opens_at(scheduled_start_at: dt.datetime) -> dt.datetime:
    """Earliest instant an arrival may be recorded for this shift."""
    return scheduled_start_at - dt.timedelta(minutes=ARRIVAL_EARLY_MINUTES)


def finish_window_opens_at(scheduled_end_at: dt.datetime) -> dt.datetime:
    """Earliest instant the mutual early-finish window opens (``end - 60m``).

    Inside ``[end - 60m, end)`` the worker may request an early finish and
    only the employer's acceptance completes the day; the ordinary
    unilateral tap is available at/after the scheduled end.
    """
    return scheduled_end_at - dt.timedelta(minutes=FINISH_EARLY_MINUTES)


def due_paise(*, agreed_wage_paise: int, wage_adjustment_paise: int) -> int:
    """Authoritative amount currently due for one daily unit (signed adjustment)."""
    return agreed_wage_paise + wage_adjustment_paise


def is_terminal(status: str) -> bool:
    """Whether a day status counts toward job-completion derivation."""
    return status in TERMINAL_DAY_STATES


def haversine_distance_m(
    latitude_a: float,
    longitude_a: float,
    latitude_b: float,
    longitude_b: float,
) -> int:
    """Great-circle distance in whole metres, rounded half-up.

    Coordinates are transient inputs only: callers persist the returned
    rounded distance (and the within-radius flag), never the raw values.
    """
    earth_radius_m = 6_371_000.0
    phi_a = math.radians(latitude_a)
    phi_b = math.radians(latitude_b)
    delta_phi = math.radians(latitude_b - latitude_a)
    delta_lambda = math.radians(longitude_b - longitude_a)
    chord = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi_a) * math.cos(phi_b) * math.sin(delta_lambda / 2) ** 2
    )
    central = 2 * math.asin(min(1.0, math.sqrt(chord)))
    metres = Decimal(str(earth_radius_m * central))
    return int(metres.to_integral_value(rounding=ROUND_HALF_UP))


def unit_id_of(day_id: uuid.UUID) -> str:
    """Stable string form used in durable event/outbox identities."""
    return str(day_id)
