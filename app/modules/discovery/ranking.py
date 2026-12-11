"""The binding E12 ranking formula (Prompt 11), with the Part M6 fairness correction.

This module is the single implementation of candidate scoring. The SQL
expression built in :mod:`app.modules.discovery.repository` mirrors these
functions operation-for-operation (IEEE-754 double precision in the same order),
and the test suite asserts SQL/application parity on fixed data. Nothing here
invents weights: the coefficients are the recovered E12 values, clamped 0..100.

Binding formula (docs/guide/PART_E_state_machines_rules.md E12, Part M M6)::

    score = clamp(
        35 * honour/100
        + 25 * proximity            (block 1.0, pincode 0.7, district 0.6, else 0.2)
        + 20 * reliability          (M6: (completed + 2) / (completed + no_shows + 4))
        + 10 * response_speed       (1.0 <= 3 min, 0 at >= 10 min, 0.5 unknown)
        + 10 * experience           (min(years, 10) / 10)
        + newcomer_boost            (+5 when jobs_completed < 3),
        0, 100)

Part M6 supersedes the legacy E12 reliability denominator: unanswered requests
(``no_responses``) are **not** part of reliability, rejecting or ignoring a job
request is never penalised, and no inactivity or response-rate penalty exists.
Reliability counts come from the rolling 90-day authoritative Honour event
history (non-reversed ``completed_work`` / ``worker_no_show`` occurrences), not
from the lifetime profile counters.

The geographic predicate order is the recovered E12 order (block, then pincode,
then district, then else) and is applied faithfully even though its numeric
pincode factor (0.7) sits above the district factor (0.6): blast *tier*
precedence (Part M6: block > district > other eligible pincode) is a separate
contract and is implemented separately (see :mod:`app.modules.discovery.eligibility`).
Overlapping classifications resolve to the first matching predicate.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Final

#: Fixed E12 coefficients. Deliberately code constants, not runtime settings:
#: arbitrary ranking configuration is out of scope for every prompt.
WEIGHT_HONOUR: Final[float] = 35.0
WEIGHT_PROXIMITY: Final[float] = 25.0
WEIGHT_RELIABILITY: Final[float] = 20.0
WEIGHT_RESPONSE_SPEED: Final[float] = 10.0
WEIGHT_EXPERIENCE: Final[float] = 10.0
NEWCOMER_BOOST: Final[float] = 5.0
NEWCOMER_JOBS_THRESHOLD: Final[int] = 3

PROXIMITY_BLOCK: Final[float] = 1.0
PROXIMITY_PINCODE: Final[float] = 0.7
PROXIMITY_DISTRICT: Final[float] = 0.6
PROXIMITY_OTHER: Final[float] = 0.2

#: Response-speed anchors: 1.0 at or below three minutes, linear to 0 at ten.
RESPONSE_FAST_SECONDS: Final[int] = 180
RESPONSE_ZERO_SECONDS: Final[int] = 600
RESPONSE_UNKNOWN: Final[float] = 0.5

RELIABILITY_SMOOTHING: Final[tuple[int, int]] = (2, 4)
EXPERIENCE_YEARS_CAP: Final[int] = 10

#: The rolling reliability window (Part M6 "last 90 days of events").
RELIABILITY_WINDOW_DAYS: Final[int] = 90


@dataclass(frozen=True, slots=True)
class ScoreBreakdown:
    """Every binding input and its weighted contribution (admin debug only)."""

    honour_normalized: float
    proximity: float
    reliability: float
    response_speed: float
    experience_normalized: float
    newcomer_boost: float
    score: float

    def as_dict(self) -> dict[str, float | dict[str, float]]:
        return {
            "honour": {
                "normalized": self.honour_normalized,
                "contribution": WEIGHT_HONOUR * self.honour_normalized,
            },
            "proximity": {
                "factor": self.proximity,
                "contribution": WEIGHT_PROXIMITY * self.proximity,
            },
            "reliability": {
                "factor": self.reliability,
                "contribution": WEIGHT_RELIABILITY * self.reliability,
            },
            "response_speed": {
                "factor": self.response_speed,
                "contribution": WEIGHT_RESPONSE_SPEED * self.response_speed,
            },
            "experience": {
                "normalized": self.experience_normalized,
                "contribution": WEIGHT_EXPERIENCE * self.experience_normalized,
            },
            "newcomer_boost": {
                "factor": self.newcomer_boost,
                "contribution": self.newcomer_boost,
            },
            "score": self.score,
        }


def proximity_factor(
    *,
    worker_block_id: object | None,
    worker_district_id: object | None,
    worker_pincode: str | None,
    anchor_block_id: object | None,
    anchor_district_id: object | None,
    anchor_pincode: str | None,
) -> float:
    """Recovered E12 proximity factors in the recovered predicate order.

    Same block -> 1.0; else same *valid* pincode -> 0.7; else same district ->
    0.6; else 0.2. Missing or malformed pincodes never match each other (U-3:
    exact validated six-digit equality only). A same-block worker also matching
    a pincode resolves to 1.0: overlapping classifications take the first
    matching predicate.
    """
    if (
        worker_block_id is not None
        and anchor_block_id is not None
        and worker_block_id == anchor_block_id
    ):
        return PROXIMITY_BLOCK
    if (
        _valid_pincode(worker_pincode)
        and _valid_pincode(anchor_pincode)
        and worker_pincode == anchor_pincode
    ):
        return PROXIMITY_PINCODE
    if (
        worker_district_id is not None
        and anchor_district_id is not None
        and worker_district_id == anchor_district_id
    ):
        return PROXIMITY_DISTRICT
    return PROXIMITY_OTHER


def _valid_pincode(value: str | None) -> bool:
    return value is not None and len(value) == 6 and value.isdigit()


def reliability_factor(completed: int, no_shows: int) -> float:
    """M6-smoothed reliability over verified work/no-show findings.

    ``(completed + 2) / (completed + no_shows + 4)``. Unanswered or rejected
    requests are excluded by contract (Part M6 supersedes the legacy E12
    ``no_responses`` term).
    """
    numerator, denominator = RELIABILITY_SMOOTHING
    return (completed + numerator) / (completed + no_shows + denominator)


def response_speed_factor(avg_response_seconds: int | None) -> float:
    """Answered-request response speed only; unknown history is neutral 0.5.

    NULL (no qualifying answered history — the only representation before
    Prompt 12 maintains this field) and any out-of-range value are *unknown*
    and must never read as a perfect score. Unanswered requests are never
    converted into observations.
    """
    if avg_response_seconds is None or avg_response_seconds < 0:
        return RESPONSE_UNKNOWN
    if avg_response_seconds <= RESPONSE_FAST_SECONDS:
        return 1.0
    if avg_response_seconds >= RESPONSE_ZERO_SECONDS:
        return 0.0
    return (RESPONSE_ZERO_SECONDS - avg_response_seconds) / (
        RESPONSE_ZERO_SECONDS - RESPONSE_FAST_SECONDS
    )


def experience_factor(experience_years: int) -> float:
    return min(max(experience_years, 0), EXPERIENCE_YEARS_CAP) / EXPERIENCE_YEARS_CAP


def newcomer_boost(jobs_completed: int) -> float:
    return NEWCOMER_BOOST if jobs_completed < NEWCOMER_JOBS_THRESHOLD else 0.0


def compute_score(
    *,
    honour_score: int,
    proximity: float,
    completed: int,
    no_shows: int,
    avg_response_seconds: int | None,
    experience_years: int,
    jobs_completed: int,
) -> float:
    """Deterministic binding score, clamped to 0..100."""
    honour_normalized = honour_score / 100.0
    raw = (
        WEIGHT_HONOUR * honour_normalized
        + WEIGHT_PROXIMITY * proximity
        + WEIGHT_RELIABILITY * reliability_factor(completed, no_shows)
        + WEIGHT_RESPONSE_SPEED * response_speed_factor(avg_response_seconds)
        + WEIGHT_EXPERIENCE * experience_factor(experience_years)
        + newcomer_boost(jobs_completed)
    )
    return max(0.0, min(raw, 100.0))


def breakdown(
    *,
    honour_score: int,
    proximity: float,
    completed: int,
    no_shows: int,
    avg_response_seconds: int | None,
    experience_years: int,
    jobs_completed: int,
) -> ScoreBreakdown:
    honour_normalized = honour_score / 100.0
    reliability = reliability_factor(completed, no_shows)
    response = response_speed_factor(avg_response_seconds)
    experience = experience_factor(experience_years)
    boost = newcomer_boost(jobs_completed)
    raw = (
        WEIGHT_HONOUR * honour_normalized
        + WEIGHT_PROXIMITY * proximity
        + WEIGHT_RELIABILITY * reliability
        + WEIGHT_RESPONSE_SPEED * response
        + WEIGHT_EXPERIENCE * experience
        + boost
    )
    return ScoreBreakdown(
        honour_normalized=honour_normalized,
        proximity=proximity,
        reliability=reliability,
        response_speed=response,
        experience_normalized=experience,
        newcomer_boost=boost,
        score=max(0.0, min(raw, 100.0)),
    )


def reliability_window_start(now: dt.datetime) -> dt.datetime:
    """Inclusive lower bound of the rolling 90-day window (tested at the edge)."""
    return now - dt.timedelta(days=RELIABILITY_WINDOW_DAYS)


__all__ = [
    "EXPERIENCE_YEARS_CAP",
    "NEWCOMER_BOOST",
    "NEWCOMER_JOBS_THRESHOLD",
    "PROXIMITY_BLOCK",
    "PROXIMITY_DISTRICT",
    "PROXIMITY_OTHER",
    "PROXIMITY_PINCODE",
    "RELIABILITY_WINDOW_DAYS",
    "RESPONSE_FAST_SECONDS",
    "RESPONSE_UNKNOWN",
    "RESPONSE_ZERO_SECONDS",
    "WEIGHT_EXPERIENCE",
    "WEIGHT_HONOUR",
    "WEIGHT_PROXIMITY",
    "WEIGHT_RELIABILITY",
    "WEIGHT_RESPONSE_SPEED",
    "ScoreBreakdown",
    "breakdown",
    "compute_score",
    "experience_factor",
    "newcomer_boost",
    "proximity_factor",
    "reliability_factor",
    "reliability_window_start",
    "response_speed_factor",
]
