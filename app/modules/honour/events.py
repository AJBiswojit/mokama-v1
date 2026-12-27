"""Binding Honour event catalogue and policy constants (Prompt 08).

Part M M6 is binding and refines the Part E8 table where they overlap; the
numeric weights come from the typed ``HONOUR_*`` settings registered from E8.
Everything in this module is policy surface shared by the engine, the
verification handler and later producer modules: one enum, one key builder, one
counter map, one label policy. No scoring arithmetic lives anywhere else.

Fairness invariants that must survive any configuration:

* Rejecting a job request, missing an unanswered request and raising a dispute
  never carry a score penalty (mandatory zero weights, also frozen in the
  settings registry bounds).
* Responsiveness counters are diagnostics, never indirect reputation penalties.
* The clamp is 0..100 applied sequentially after every effective delta; the
  initial score is 50.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.db.models.enums import HonourEventType

Role = Literal["worker", "employer"]

ROLES: Final[frozenset[str]] = frozenset({"worker", "employer"})

#: Binding initial Honour Score (frozen policy; also frozen in the registry).
SCORE_START: Final[int] = 50
#: Binding score range. A Part M engine invariant, not a setting.
SCORE_MIN: Final[int] = 0
SCORE_MAX: Final[int] = 100

#: E8 labels with binding thresholds and exact binding names.
LABEL_THRESHOLDS: Final[tuple[tuple[int, str], ...]] = (
    (85, "Excellent"),
    (70, "Good"),
    (50, "Average"),
    (30, "Below Average"),
    (0, "Poor"),
)

#: Fast-acceptance window: "accepted within 5 minutes" (binding E8 boundary).
FAST_ACCEPT_WINDOW: Final[dt.timedelta] = dt.timedelta(minutes=5)
#: Fast-acceptance rewards land on the worker's local day (Asia/Kolkata).
IST: Final[dt.timezone] = dt.timezone(dt.timedelta(hours=5, minutes=30), "Asia/Kolkata")

#: Default no-show timing policy (owner decision C4, Prompt 15; refined by
#: the Prompt 15 targeted corrections): one shared calculation across the
#: work service, the scheduler handlers/materialization, manual eligibility
#: checks and Honour validation — ``min(scheduled_start + declare_after,
#: scheduled_end)`` for the cutoff and ``min(scheduled_start + reminder_after,
#: cutoff - 15m)`` for the reminder. The applicable offsets are the immutable
#: booking-policy snapshot values captured at offer time
#: (``no_show_declare_seconds`` / ``no_show_reminder_seconds`` in the accepted
#: terms snapshot), never live settings, so a later operator change can never
#: reinterpret an accepted booking. Bookings whose snapshot predates those
#: fields resolve deterministically to these defaults — the previously
#: binding 4h/2h constants — without fabricating historical provenance.
NO_SHOW_CUTOFF: Final[dt.timedelta] = dt.timedelta(hours=4)
NO_SHOW_DECLARE_DEFAULT_SECONDS: Final[int] = 14400
NO_SHOW_REMINDER_DEFAULT_SECONDS: Final[int] = 7200

#: Registry bounds for both offsets (settings_registry NO_SHOW_*_SECONDS).
_NO_SHOW_POLICY_MIN_SECONDS: Final[int] = 60
_NO_SHOW_POLICY_MAX_SECONDS: Final[int] = 24 * 3600


def no_show_policy_seconds(terms_snapshot: Any) -> tuple[int, int]:
    """Resolve ``(declare_after_seconds, reminder_after_seconds)`` for a booking.

    Reads the immutable snapshot fields captured at offer time. Missing or
    out-of-policy values (historical bookings predating the fields) resolve
    to the deterministic defaults above; no provenance is invented.
    """
    if not isinstance(terms_snapshot, dict):
        return (
            NO_SHOW_DECLARE_DEFAULT_SECONDS,
            NO_SHOW_REMINDER_DEFAULT_SECONDS,
        )

    def _value(key: str, default: int) -> int:
        raw = terms_snapshot.get(key)
        if isinstance(raw, bool) or not isinstance(raw, int):
            return default
        if raw < _NO_SHOW_POLICY_MIN_SECONDS or raw > _NO_SHOW_POLICY_MAX_SECONDS:
            return default
        return raw

    return (
        _value("no_show_declare_seconds", NO_SHOW_DECLARE_DEFAULT_SECONDS),
        _value("no_show_reminder_seconds", NO_SHOW_REMINDER_DEFAULT_SECONDS),
    )


def no_show_cutoff(
    scheduled_start_at: dt.datetime,
    scheduled_end_at: dt.datetime,
    declare_after_seconds: int | None = None,
) -> dt.datetime:
    """The single authoritative no-show cutoff for one scheduled shift."""
    offset = (
        NO_SHOW_CUTOFF
        if declare_after_seconds is None
        else dt.timedelta(seconds=int(declare_after_seconds))
    )
    return min(scheduled_start_at + offset, scheduled_end_at)


def no_show_reminder_at(
    scheduled_start_at: dt.datetime,
    cutoff: dt.datetime,
    reminder_after_seconds: int | None = None,
) -> dt.datetime:
    """The single authoritative no-show reminder instant for one shift."""
    offset = dt.timedelta(
        seconds=NO_SHOW_REMINDER_DEFAULT_SECONDS
        if reminder_after_seconds is None
        else int(reminder_after_seconds)
    )
    return min(scheduled_start_at + offset, cutoff - dt.timedelta(minutes=15))


#: Mandatory zero-weight fairness events. The engine treats these as weight 0
#: unconditionally: a nonzero configured value could never change them.
FAIRNESS_ZERO_TYPES: Final[frozenset[HonourEventType]] = frozenset(
    {
        HonourEventType.NO_RESPONSE,
        HonourEventType.REJECTED_REQUEST,
        HonourEventType.DISPUTE_RAISED,
        HonourEventType.DISPUTE_NEUTRAL,
    }
)

#: Pure diagnostic events with no consequential factual finding: not appealable
#: (the approved policy allows zero-delta appeals only where the event contains
#: a consequential factual finding).
NON_APPEALABLE_TYPES: Final[frozenset[HonourEventType]] = frozenset(
    {
        HonourEventType.NO_RESPONSE,
        HonourEventType.REJECTED_REQUEST,
        HonourEventType.DISPUTE_RAISED,
    }
)

#: Weight settings key per event type. ``None`` means the delta is authorized
#: per operation (admin adjustment) or computed (correction).
WEIGHT_SETTINGS: Final[dict[HonourEventType, str | None]] = {
    HonourEventType.COMPLETED_WORK: "HONOUR_COMPLETED_WORK_DELTA",
    HonourEventType.FAST_ACCEPT: "HONOUR_FAST_ACCEPT_DELTA",
    HonourEventType.NO_RESPONSE: "HONOUR_NO_RESPONSE_DELTA",
    HonourEventType.REJECTED_REQUEST: "HONOUR_REJECTED_REQUEST_DELTA",
    HonourEventType.WORKER_NO_SHOW: "HONOUR_NO_SHOW_DELTA",
    HonourEventType.WORKER_CANCEL: "HONOUR_WORKER_CANCEL_DELTA",
    HonourEventType.EMPLOYER_ON_TIME: "HONOUR_EMPLOYER_ON_TIME_DELTA",
    HonourEventType.FUNDING_MISSED: "HONOUR_FUNDING_MISSED_DELTA",
    HonourEventType.EMPLOYER_LATE_CANCEL: "HONOUR_EMPLOYER_LATE_CANCEL_DELTA",
    HonourEventType.EMPLOYER_SILENT_REVIEW: "HONOUR_EMPLOYER_SILENT_REVIEW_DELTA",
    HonourEventType.DISPUTE_RAISED: "HONOUR_DISPUTE_RAISED_DELTA",
    HonourEventType.DISPUTE_LOST: "HONOUR_DISPUTE_LOST_DELTA",
    HonourEventType.DISPUTE_WON: "HONOUR_DISPUTE_WON_DELTA",
    HonourEventType.DISPUTE_NEUTRAL: "HONOUR_DISPUTE_NEUTRAL_DELTA",
    HonourEventType.DISPUTE_FRIVOLOUS: "HONOUR_DISPUTE_FRIVOLOUS_DELTA",
    HonourEventType.ADMIN_ADJUST: None,
    HonourEventType.CORRECTION: None,
}

#: Roles each event type may be applied to. ``completed_work`` is the worker
#: reward; the employer-side occurrence records the business counter only.
EVENT_ROLES: Final[dict[HonourEventType, frozenset[str]]] = {
    HonourEventType.COMPLETED_WORK: frozenset({"worker", "employer"}),
    HonourEventType.FAST_ACCEPT: frozenset({"worker"}),
    HonourEventType.NO_RESPONSE: frozenset({"worker"}),
    HonourEventType.REJECTED_REQUEST: frozenset({"worker"}),
    HonourEventType.WORKER_NO_SHOW: frozenset({"worker"}),
    HonourEventType.WORKER_CANCEL: frozenset({"worker"}),
    HonourEventType.EMPLOYER_ON_TIME: frozenset({"employer"}),
    HonourEventType.FUNDING_MISSED: frozenset({"employer"}),
    HonourEventType.EMPLOYER_LATE_CANCEL: frozenset({"employer"}),
    HonourEventType.EMPLOYER_SILENT_REVIEW: frozenset({"employer"}),
    HonourEventType.DISPUTE_RAISED: frozenset({"worker", "employer"}),
    HonourEventType.DISPUTE_LOST: frozenset({"worker", "employer"}),
    HonourEventType.DISPUTE_WON: frozenset({"worker", "employer"}),
    HonourEventType.DISPUTE_NEUTRAL: frozenset({"worker", "employer"}),
    HonourEventType.DISPUTE_FRIVOLOUS: frozenset({"worker", "employer"}),
    HonourEventType.ADMIN_ADJUST: frozenset({"worker", "employer"}),
    HonourEventType.CORRECTION: frozenset({"worker", "employer"}),
}

#: Durable scope type per event type (Part M/D7 per-scope identity keys).
#: ``work_day``/``hourly_session`` events accept either scope type.
EVENT_SCOPES: Final[dict[HonourEventType, frozenset[str]]] = {
    HonourEventType.COMPLETED_WORK: frozenset({"assignment"}),
    HonourEventType.FAST_ACCEPT: frozenset({"assignment"}),
    HonourEventType.NO_RESPONSE: frozenset({"request"}),
    HonourEventType.REJECTED_REQUEST: frozenset({"request"}),
    HonourEventType.WORKER_NO_SHOW: frozenset({"work_day", "hourly_session"}),
    HonourEventType.WORKER_CANCEL: frozenset({"assignment"}),
    HonourEventType.EMPLOYER_ON_TIME: frozenset({"assignment"}),
    HonourEventType.FUNDING_MISSED: frozenset({"funding_obligation"}),
    HonourEventType.EMPLOYER_LATE_CANCEL: frozenset({"assignment"}),
    HonourEventType.EMPLOYER_SILENT_REVIEW: frozenset({"work_day", "hourly_session"}),
    HonourEventType.DISPUTE_RAISED: frozenset({"dispute"}),
    HonourEventType.DISPUTE_LOST: frozenset({"dispute"}),
    HonourEventType.DISPUTE_WON: frozenset({"dispute"}),
    HonourEventType.DISPUTE_NEUTRAL: frozenset({"dispute"}),
    HonourEventType.DISPUTE_FRIVOLOUS: frozenset({"dispute"}),
    HonourEventType.ADMIN_ADJUST: frozenset({"admin_operation"}),
    HonourEventType.CORRECTION: frozenset({"honour_event"}),
}

#: Binding event-to-counter map. Counters represent currently-upheld findings
#: for their business meaning: recording an event increments, overturning that
#: finding through an authorised correction decrements (floor 0). Admin
#: adjustments never touch counters. Zero-weight request events still update
#: the informational ``no_responses`` diagnostic.
COUNTER_EFFECTS: Final[dict[tuple[HonourEventType, str], str]] = {
    (HonourEventType.COMPLETED_WORK, "worker"): "jobs_completed",
    (HonourEventType.COMPLETED_WORK, "employer"): "jobs_completed",
    (HonourEventType.WORKER_NO_SHOW, "worker"): "no_shows",
    (HonourEventType.NO_RESPONSE, "worker"): "no_responses",
    (HonourEventType.FUNDING_MISSED, "employer"): "late_fundings",
}

COUNTER_NAMES: Final[frozenset[str]] = frozenset(COUNTER_EFFECTS.values())

#: Durable identity pattern (Part D7): event_type:scope_type:scope_id:user_id:role
KEY_PATTERN: Final[str] = "{event_type}:{scope_type}:{scope_id}:{user_id}:{role}"
MAX_KEY_LENGTH: Final[int] = 255

#: Bounded human reason shown to the subject in their history.
REASON_MAX_LENGTH: Final[int] = 500
#: Bound for the typed appeal statement field.
STATEMENT_MAX_LENGTH: Final[int] = 2000
#: Caller-scoped administrative operation reference (durable identity input).
OPERATION_REF_PATTERN: Final[str] = r"^[A-Za-z0-9_-]{8,64}$"


def label_for(score: int) -> str:
    """The binding label for a score (fixed V1 thresholds, exact E8 names)."""
    for threshold, name in LABEL_THRESHOLDS:
        if score >= threshold:
            return name
    return LABEL_THRESHOLDS[-1][1]


def clamp(value: int) -> int:
    """Part M sequential clamp: 0..100 after every effective delta."""
    return max(SCORE_MIN, min(SCORE_MAX, value))


def local_day_bounds(now: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    """UTC bounds of the Asia/Kolkata calendar day containing ``now``."""
    local = now.astimezone(IST)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + dt.timedelta(days=1)
    return start_local.astimezone(dt.UTC), end_local.astimezone(dt.UTC)


def build_event_key(
    event_type: HonourEventType | str,
    scope_type: str,
    scope_id: str,
    user_id: uuid.UUID,
    role: str,
) -> str:
    """Durable Honour event identity (Part D7 pattern).

    The scope id must name the authoritative business occurrence (assignment,
    request, work day, hourly session, dispute, funding obligation, original
    Honour event, or a caller-scoped administrative operation) so retries and
    replay collapse into one event while separate legitimate occurrences never
    do. Random or expiring identifiers are rejected by construction.
    """
    type_value = str(event_type)
    for part, label in (
        (type_value, "event_type"),
        (scope_type, "scope_type"),
        (scope_id, "scope_id"),
        (str(user_id), "user_id"),
        (role, "role"),
    ):
        if not part or ":" in part or len(part) > 128:
            raise ValueError(f"invalid {label} for honour event identity")
    key = KEY_PATTERN.format(
        event_type=type_value,
        scope_type=scope_type,
        scope_id=scope_id,
        user_id=user_id,
        role=role,
    )
    if len(key) > MAX_KEY_LENGTH:
        raise ValueError("honour event identity exceeds 255 characters")
    return key


# --- typed, allowlisted evidence contracts ---------------------------------
#
# Evidence is deliberately narrow: bounded scalars and attestation flags the
# engine cross-checks against authoritative rows. No free-form JSON, no file
# references, no credentials. Future producers must satisfy these contracts;
# where the producing workflow does not exist yet, the production producer
# stays unavailable and only synthetic fixtures exercise the contract.


class EvidenceBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssignmentEvidence(EvidenceBase):
    assignment_id: uuid.UUID


class CompletedWorkEvidence(AssignmentEvidence):
    completed_at: dt.datetime
    payment_confirmed: bool
    payment_mode: Literal["ESCROW", "RECORD_ONLY"]
    payment_reference: str | None = Field(default=None, max_length=128)
    external_payment_confirmed: bool | None = None


class FastAcceptEvidence(AssignmentEvidence):
    request_id: uuid.UUID
    booking_confirmed: bool
    payment_mode: Literal["ESCROW", "RECORD_ONLY"]
    funding_confirmed: bool | None = None
    payment_reference: str | None = Field(default=None, max_length=128)


class RequestEvidence(EvidenceBase):
    request_id: uuid.UUID


class WorkerCancelEvidence(AssignmentEvidence):
    cancelled_at: dt.datetime


class EmployerOnTimeEvidence(AssignmentEvidence):
    payment_mode: Literal["ESCROW", "RECORD_ONLY"]
    funding_on_time: bool | None = None
    approval_on_time: bool
    payment_on_time: bool


class FundingMissedEvidence(AssignmentEvidence):
    obligation_id: uuid.UUID | None = None


class EmployerLateCancelEvidence(AssignmentEvidence):
    cancelled_at: dt.datetime
    shift_start_at: dt.datetime
    free_window_hours: int | None = Field(default=None, ge=0)


class WorkUnitEvidence(EvidenceBase):
    work_day_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None


class NoShowEvidence(WorkUnitEvidence):
    no_fault_exception: bool
    arrival_recorded: bool


class SilentReviewEvidence(WorkUnitEvidence):
    review_window_expired: bool
    auto_approved: bool


class DisputeEvidence(EvidenceBase):
    dispute_id: uuid.UUID


class DisputeOutcomeEvidence(DisputeEvidence):
    fault_attributed_to: uuid.UUID


class DisputeFrivolousEvidence(DisputeEvidence):
    frivolous_finding: bool
    finding_note: str = Field(min_length=3, max_length=REASON_MAX_LENGTH)


class DisputeNeutralEvidence(DisputeEvidence):
    outcome: Literal["NEUTRAL", "SPLIT"]


class AdminAdjustEvidence(EvidenceBase):
    operation_ref: str = Field(pattern=OPERATION_REF_PATTERN)


class CorrectionEvidence(EvidenceBase):
    reverses_event_id: uuid.UUID
    appeal_id: uuid.UUID | None = None


EVIDENCE_MODELS: Final[dict[HonourEventType, type[EvidenceBase]]] = {
    HonourEventType.COMPLETED_WORK: CompletedWorkEvidence,
    HonourEventType.FAST_ACCEPT: FastAcceptEvidence,
    HonourEventType.NO_RESPONSE: RequestEvidence,
    HonourEventType.REJECTED_REQUEST: RequestEvidence,
    HonourEventType.WORKER_NO_SHOW: NoShowEvidence,
    HonourEventType.WORKER_CANCEL: WorkerCancelEvidence,
    HonourEventType.EMPLOYER_ON_TIME: EmployerOnTimeEvidence,
    HonourEventType.FUNDING_MISSED: FundingMissedEvidence,
    HonourEventType.EMPLOYER_LATE_CANCEL: EmployerLateCancelEvidence,
    HonourEventType.EMPLOYER_SILENT_REVIEW: SilentReviewEvidence,
    HonourEventType.DISPUTE_RAISED: DisputeEvidence,
    HonourEventType.DISPUTE_LOST: DisputeOutcomeEvidence,
    HonourEventType.DISPUTE_WON: DisputeOutcomeEvidence,
    HonourEventType.DISPUTE_NEUTRAL: DisputeNeutralEvidence,
    HonourEventType.DISPUTE_FRIVOLOUS: DisputeFrivolousEvidence,
    HonourEventType.ADMIN_ADJUST: AdminAdjustEvidence,
    HonourEventType.CORRECTION: CorrectionEvidence,
}


def parse_evidence(event_type: HonourEventType, raw: dict[str, Any] | None) -> EvidenceBase:
    model = EVIDENCE_MODELS[event_type]
    try:
        return model.model_validate(raw or {})
    except ValueError as exc:  # pydantic ValidationError is a ValueError
        raise ValueError(f"invalid evidence for {event_type.value}: {exc}") from exc
