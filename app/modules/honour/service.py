"""Honour Score mutation engine (Prompt 08).

One reusable service. Every score change in the product must flow through
:func:`apply_event` (or the thin appeal/adjust entry points that call it); no
controller or API client can set a profile score directly.

Transaction ownership contract (Part C3 / Prompt 08):

* ``apply_event(session, ...)`` joins the caller's open transaction and never
  commits. A future business producer that already owns a Unit of Work calls
  this so its business event and the Honour mutation commit atomically.
* The entry points in :class:`HonourScoreService` own one Unit of Work per
  use case when called standalone.
* HTTP routes wrap mutating entry points in the existing idempotency context,
  which owns the transaction and passes its session in.

Documented lock order inside this module: an appeal row is locked before the
authoritative profile row (decide path); event paths lock only the profile
row; no path takes these locks in the opposite order. The profile row lock
serialises score transitions and sequence allocation per user and role.

The forward-compensation correction policy: a correction's requested delta is
the negative of the original event's *effective* delta and is clamped again at
the current score. A correction does not reconstruct the counterfactual score
that would exist had the original event never occurred; history is preserved
verbatim and never recalculated.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any, Protocol, cast

from sqlalchemy import select

from app.core.errors import Conflict, Forbidden, NotFound, ValidationFailed
from app.core.uow import TransactionSession
from app.db.models.enums import HonourEventType
from app.db.models.identity import AdminUser
from app.db.models.trust_ops import HonourAppeal, HonourEvent, OutboxEvent
from app.modules.admin_auth import permissions as admin_permissions
from app.modules.admin_auth.audit import audit
from app.modules.honour import events as policy
from app.modules.honour import repository as repo
from app.modules.honour.events import (
    AdminAdjustEvidence,
    AssignmentEvidence,
    CompletedWorkEvidence,
    CorrectionEvidence,
    DisputeEvidence,
    DisputeFrivolousEvidence,
    DisputeNeutralEvidence,
    DisputeOutcomeEvidence,
    EmployerLateCancelEvidence,
    EmployerOnTimeEvidence,
    FastAcceptEvidence,
    FundingMissedEvidence,
    NoShowEvidence,
    RequestEvidence,
    SilentReviewEvidence,
    WorkerCancelEvidence,
)

NO_SHOW_CUTOFF = dt.timedelta(hours=4)
LATE_CANCEL_WINDOW = dt.timedelta(hours=12)


class SettingsReader(Protocol):
    """The typed business-settings service (``SettingsService.get``)."""

    async def get(self, key: str) -> Any: ...


@dataclass(frozen=True, slots=True)
class AdminActor:
    """Administrator identity for a mutation.

    Role, attestation and identity association are always re-read from the
    authoritative admin row inside the mutation transaction (``_recheck_admin``)
    rather than trusted from the token or from entry-time checks.
    """

    actor_id: uuid.UUID
    session_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class AppliedEvent:
    id: uuid.UUID
    event_type: str
    requested_delta: int
    effective_delta: int
    score_before: int
    score_after: int
    sequence_no: int
    idempotency_key: str
    duplicate: bool = False


@dataclass(frozen=True, slots=True)
class _ResolvedScope:
    job_id: uuid.UUID | None
    dispute_id: uuid.UUID | None
    assignment_id: uuid.UUID | None
    reverses_event_id: uuid.UUID | None
    appeal_id: uuid.UUID | None
    original: HonourEvent | None
    authorised_delta: int | None = None


def _event_type(value: HonourEventType | str) -> HonourEventType:
    if isinstance(value, HonourEventType):
        return value
    try:
        return HonourEventType(value)
    except ValueError as exc:
        raise ValidationFailed(details={"reason": "unknown_honour_event_type"}) from exc


def _validate_reason(reason: str) -> str:
    cleaned = reason.strip()
    if not cleaned or len(cleaned) > policy.REASON_MAX_LENGTH:
        raise ValidationFailed(details={"reason": "invalid_honour_reason"})
    return cleaned


async def _load_subject(session: TransactionSession, user_id: uuid.UUID, role: str) -> None:
    account = await repo.account(session, user_id)
    if account is None or account.deleted_at is not None or account.status == "deleted":
        raise ValidationFailed(details={"reason": "unknown_honour_subject"})
    if await repo.role_assignment(session, user_id, role) is None:
        raise ValidationFailed(details={"reason": "role_not_held"})


def _party_ok(role: str, user_id: uuid.UUID, assignment: Any) -> bool:
    if role == "worker":
        return bool(assignment.worker_id == user_id)
    return bool(assignment.employer_id == user_id)


async def _resolve_scope(
    session: TransactionSession,
    *,
    kind: HonourEventType,
    role: str,
    user_id: uuid.UUID,
    scope_type: str,
    scope_id: str,
    evidence: policy.EvidenceBase,
    now: dt.datetime,
) -> _ResolvedScope:
    """Validate typed evidence against authoritative rows and resolve refs."""
    if scope_type not in policy.EVENT_SCOPES[kind]:
        raise ValidationFailed(details={"reason": "scope_type_not_allowed"})

    if kind in {
        HonourEventType.COMPLETED_WORK,
        HonourEventType.FAST_ACCEPT,
        HonourEventType.WORKER_CANCEL,
        HonourEventType.EMPLOYER_ON_TIME,
        HonourEventType.FUNDING_MISSED,
        HonourEventType.EMPLOYER_LATE_CANCEL,
    }:
        assert isinstance(evidence, AssignmentEvidence)
        expected_scope = (
            str(evidence.obligation_id)
            if isinstance(evidence, FundingMissedEvidence) and evidence.obligation_id is not None
            else str(evidence.assignment_id)
        )
        if expected_scope != scope_id:
            raise ValidationFailed(details={"reason": "scope_evidence_mismatch"})
        assignment = await repo.booking_assignment(session, evidence.assignment_id)
        if assignment is None:
            raise ValidationFailed(details={"reason": "unknown_assignment"})
        if not _party_ok(role, user_id, assignment):
            raise ValidationFailed(details={"reason": "assignment_party_mismatch"})
        return await _resolve_assignment_event(
            session,
            kind=kind,
            role=role,
            evidence=evidence,
            assignment=assignment,
            now=now,
        )

    if kind in {HonourEventType.NO_RESPONSE, HonourEventType.REJECTED_REQUEST}:
        assert isinstance(evidence, RequestEvidence)
        if str(evidence.request_id) != scope_id:
            raise ValidationFailed(details={"reason": "scope_evidence_mismatch"})
        request = await repo.job_request(session, evidence.request_id)
        if request is None or request.worker_id != user_id:
            raise ValidationFailed(details={"reason": "unknown_request"})
        expected = "EXPIRED" if kind is HonourEventType.NO_RESPONSE else "REJECTED"
        if request.status != expected:
            raise ValidationFailed(details={"reason": "request_state_mismatch"})
        return _ResolvedScope(
            job_id=request.job_id,
            dispute_id=None,
            assignment_id=None,
            reverses_event_id=None,
            appeal_id=None,
            original=None,
        )

    if kind in {HonourEventType.WORKER_NO_SHOW, HonourEventType.EMPLOYER_SILENT_REVIEW}:
        unit = await _work_unit(session, evidence)
        if str(unit.id) != scope_id or (scope_type == "work_day") != (
            getattr(evidence, "work_day_id", None) is not None
        ):
            raise ValidationFailed(details={"reason": "scope_evidence_mismatch"})
        assignment = await repo.booking_assignment(session, unit.assignment_id)
        if assignment is None or not _party_ok(role, user_id, assignment):
            raise ValidationFailed(details={"reason": "assignment_party_mismatch"})
        if kind is HonourEventType.WORKER_NO_SHOW:
            assert isinstance(evidence, NoShowEvidence)
            if evidence.no_fault_exception or evidence.arrival_recorded:
                raise ValidationFailed(details={"reason": "no_show_exception_applies"})
            arrived = (
                getattr(unit, "worker_arrived_at", None)
                or getattr(unit, "arrival_confirmed_at", None)
                or getattr(unit, "clock_in_at", None)
                or getattr(unit, "clock_in_confirmed_at", None)
            )
            if arrived is not None:
                raise ValidationFailed(details={"reason": "arrival_already_recorded"})
            # Same immutable snapshot policy as the work HTTP/scheduler paths:
            # Honour validation can never disagree about the cutoff.
            declare_seconds, _reminder = policy.no_show_policy_seconds(assignment.terms_snapshot)
            cutoff = policy.no_show_cutoff(
                unit.scheduled_start_at, unit.scheduled_end_at, declare_seconds
            )
            if now < cutoff:
                raise ValidationFailed(details={"reason": "no_show_cutoff_not_reached"})
        else:
            assert isinstance(evidence, SilentReviewEvidence)
            if not (evidence.review_window_expired and evidence.auto_approved):
                raise ValidationFailed(details={"reason": "review_window_not_expired"})
        return _ResolvedScope(
            job_id=None,
            dispute_id=None,
            assignment_id=assignment.id,
            reverses_event_id=None,
            appeal_id=None,
            original=None,
        )

    if kind in {
        HonourEventType.DISPUTE_RAISED,
        HonourEventType.DISPUTE_LOST,
        HonourEventType.DISPUTE_WON,
        HonourEventType.DISPUTE_NEUTRAL,
        HonourEventType.DISPUTE_FRIVOLOUS,
    }:
        assert isinstance(evidence, DisputeEvidence)
        if str(evidence.dispute_id) != scope_id:
            raise ValidationFailed(details={"reason": "scope_evidence_mismatch"})
        dispute_row = await repo.dispute(session, evidence.dispute_id)
        if dispute_row is None:
            raise ValidationFailed(details={"reason": "unknown_dispute"})
        if dispute_row.raised_by == user_id:
            expected_role = dispute_row.raised_by_role
        elif dispute_row.against_user_id == user_id:
            expected_role = "employer" if dispute_row.raised_by_role == "worker" else "worker"
        else:
            raise ValidationFailed(details={"reason": "dispute_party_mismatch"})
        if role != expected_role:
            raise ValidationFailed(details={"reason": "dispute_role_mismatch"})
        await _validate_dispute_outcome(kind, evidence, dispute_row, user_id)
        return _ResolvedScope(
            job_id=None,
            dispute_id=dispute_row.id,
            assignment_id=None,
            reverses_event_id=None,
            appeal_id=None,
            original=None,
        )

    if kind is HonourEventType.ADMIN_ADJUST:
        assert isinstance(evidence, AdminAdjustEvidence)
        return _ResolvedScope(
            job_id=None,
            dispute_id=None,
            assignment_id=None,
            reverses_event_id=None,
            appeal_id=None,
            original=None,
        )

    # CORRECTION
    assert isinstance(evidence, CorrectionEvidence)
    if str(evidence.reverses_event_id) != scope_id:
        raise ValidationFailed(details={"reason": "scope_evidence_mismatch"})
    original = await repo.event_by_id(session, evidence.reverses_event_id)
    if original is None:
        raise ValidationFailed(details={"reason": "unknown_original_event"})
    if original.user_id != user_id or original.role != role:
        raise ValidationFailed(details={"reason": "original_subject_mismatch"})
    if original.reverses_event_id is not None:
        raise ValidationFailed(details={"reason": "recursive_reversal_not_allowed"})
    existing = await repo.appeal_for_event(session, original.id)
    if evidence.appeal_id is not None:
        appeal = await repo.appeal_by_id(session, evidence.appeal_id)
        if (
            appeal is None
            or appeal.honour_event_id != original.id
            or appeal.appellant_id != user_id
            or appeal.state != "approved"
        ):
            raise ValidationFailed(details={"reason": "appeal_original_mismatch"})
    elif existing is None or existing.state != "approved":
        raise ValidationFailed(details={"reason": "correction_requires_authorization"})
    return _ResolvedScope(
        job_id=None,
        dispute_id=None,
        assignment_id=None,
        reverses_event_id=original.id,
        appeal_id=evidence.appeal_id,
        original=original,
    )


async def _work_unit(session: TransactionSession, evidence: policy.EvidenceBase) -> Any:
    if isinstance(evidence, NoShowEvidence | SilentReviewEvidence):
        day_id = getattr(evidence, "work_day_id", None)
        session_id = getattr(evidence, "session_id", None)
        if (day_id is None) == (session_id is None):
            raise ValidationFailed(details={"reason": "work_unit_required"})
        unit: Any
        if day_id is not None:
            unit = await repo.work_day(session, day_id)
        else:
            unit = await repo.hourly_session(session, session_id)  # type: ignore[arg-type]
        if unit is None:
            raise ValidationFailed(details={"reason": "unknown_work_unit"})
        return unit
    raise ValidationFailed(details={"reason": "work_unit_required"})


async def _validate_dispute_outcome(
    kind: HonourEventType,
    evidence: DisputeEvidence,
    dispute_row: Any,
    user_id: uuid.UUID,
) -> None:
    if kind is HonourEventType.DISPUTE_RAISED:
        if dispute_row.raised_by != user_id:
            raise ValidationFailed(details={"reason": "not_dispute_raiser"})
        return
    if dispute_row.decided_at is None or dispute_row.decision is None:
        raise ValidationFailed(details={"reason": "dispute_not_decided"})
    if kind is HonourEventType.DISPUTE_NEUTRAL:
        assert isinstance(evidence, DisputeNeutralEvidence)
        if dispute_row.decision not in {"NEUTRAL", "SPLIT"}:
            raise ValidationFailed(details={"reason": "dispute_outcome_mismatch"})
        return
    if kind is HonourEventType.DISPUTE_FRIVOLOUS:
        assert isinstance(evidence, DisputeFrivolousEvidence)
        if dispute_row.raised_by != user_id:
            raise ValidationFailed(details={"reason": "not_dispute_raiser"})
        if not (dispute_row.frivolous_flag and evidence.frivolous_finding):
            raise ValidationFailed(details={"reason": "no_explicit_frivolous_finding"})
        return
    # dispute_lost / dispute_won require explicit fault attribution. Fault is
    # never inferred from payout percentages or from losing alone, and a
    # neutral or split outcome can never be scored as a win or a loss.
    assert isinstance(evidence, DisputeOutcomeEvidence)
    winner = _decided_winner(dispute_row)
    if kind is HonourEventType.DISPUTE_LOST:
        if winner is None or winner == user_id:
            raise ValidationFailed(details={"reason": "dispute_outcome_mismatch"})
        if evidence.fault_attributed_to != user_id:
            raise ValidationFailed(details={"reason": "fault_not_attributed_to_subject"})
    else:
        counterpart = (
            dispute_row.against_user_id
            if dispute_row.raised_by == user_id
            else dispute_row.raised_by
        )
        if winner != user_id:
            raise ValidationFailed(details={"reason": "dispute_outcome_mismatch"})
        if evidence.fault_attributed_to != counterpart:
            raise ValidationFailed(details={"reason": "fault_not_attributed_to_counterpart"})


def _decided_winner(dispute_row: Any) -> uuid.UUID | None:
    """The explicitly favoured party, or ``None`` for neutral/split outcomes."""
    if dispute_row.raised_by_role == "worker":
        worker = cast(uuid.UUID, dispute_row.raised_by)
        employer = cast(uuid.UUID, dispute_row.against_user_id)
    else:
        worker = cast(uuid.UUID, dispute_row.against_user_id)
        employer = cast(uuid.UUID, dispute_row.raised_by)
    if dispute_row.decision == "FAVOUR_WORKER":
        return worker
    if dispute_row.decision == "FAVOUR_EMPLOYER":
        return employer
    return None


async def _resolve_assignment_event(
    session: TransactionSession,
    *,
    kind: HonourEventType,
    role: str,
    evidence: AssignmentEvidence,
    assignment: Any,
    now: dt.datetime,
) -> _ResolvedScope:
    refs = _ResolvedScope(
        job_id=None,
        dispute_id=None,
        assignment_id=assignment.id,
        reverses_event_id=None,
        appeal_id=None,
        original=None,
    )
    if kind is HonourEventType.COMPLETED_WORK:
        assert isinstance(evidence, CompletedWorkEvidence)
        if evidence.payment_mode != assignment.payment_mode:
            raise ValidationFailed(details={"reason": "payment_mode_mismatch"})
        if not evidence.payment_confirmed:
            raise ValidationFailed(details={"reason": "payment_not_confirmed"})
        if evidence.completed_at < assignment.accepted_at:
            raise ValidationFailed(details={"reason": "completion_before_acceptance"})
        if assignment.payment_mode == "ESCROW":
            if not evidence.payment_reference:
                raise ValidationFailed(details={"reason": "payment_reference_required"})
        elif not evidence.external_payment_confirmed:
            raise ValidationFailed(details={"reason": "external_confirmation_required"})
        return refs

    if kind is HonourEventType.FAST_ACCEPT:
        assert isinstance(evidence, FastAcceptEvidence)
        request = await repo.job_request(session, evidence.request_id)
        if request is None or request.worker_id != assignment.worker_id:
            raise ValidationFailed(details={"reason": "unknown_request"})
        if request.job_id != assignment.job_id or request.status != "ACCEPTED":
            raise ValidationFailed(details={"reason": "request_assignment_mismatch"})
        # Binding time boundary: acceptance within five minutes of the request.
        if not (
            assignment.accepted_at >= request.sent_at
            and assignment.accepted_at - request.sent_at <= policy.FAST_ACCEPT_WINDOW
        ):
            raise ValidationFailed(details={"reason": "acceptance_window_exceeded"})
        if not evidence.booking_confirmed or assignment.status not in {
            "booked",
            "in_progress",
            "completed",
        }:
            raise ValidationFailed(details={"reason": "booking_not_confirmed"})
        if evidence.payment_mode != assignment.payment_mode:
            raise ValidationFailed(details={"reason": "payment_mode_mismatch"})
        if assignment.payment_mode == "ESCROW":
            # Funding conditions apply only where an escrow funding
            # obligation exists (Part M M1/M6).
            if not evidence.funding_confirmed or not evidence.payment_reference:
                raise ValidationFailed(details={"reason": "funding_not_confirmed"})
        elif evidence.funding_confirmed is not None:
            # RECORD_ONLY follows its own confirmation contract; an escrow
            # funding requirement is never invented for it.
            raise ValidationFailed(details={"reason": "funding_not_applicable"})
        return refs

    if kind is HonourEventType.WORKER_CANCEL:
        assert isinstance(evidence, WorkerCancelEvidence)
        if evidence.cancelled_at < assignment.accepted_at:
            raise ValidationFailed(details={"reason": "cancel_before_acceptance"})
        return refs

    if kind is HonourEventType.EMPLOYER_ON_TIME:
        assert isinstance(evidence, EmployerOnTimeEvidence)
        if evidence.payment_mode != assignment.payment_mode:
            raise ValidationFailed(details={"reason": "payment_mode_mismatch"})
        if assignment.payment_mode == "ESCROW":
            obligations_ok = bool(
                evidence.funding_on_time and evidence.approval_on_time and evidence.payment_on_time
            )
        else:
            if evidence.funding_on_time is not None:
                raise ValidationFailed(details={"reason": "funding_not_applicable"})
            obligations_ok = bool(evidence.approval_on_time and evidence.payment_on_time)
        if not obligations_ok:
            raise ValidationFailed(details={"reason": "obligation_not_satisfied"})
        return refs

    if kind is HonourEventType.FUNDING_MISSED:
        assert isinstance(evidence, FundingMissedEvidence)
        if assignment.payment_mode != "ESCROW":
            # A missed-funding penalty needs an actual funding obligation.
            raise ValidationFailed(details={"reason": "no_funding_obligation"})
        if assignment.booking_deadline > now:
            raise ValidationFailed(details={"reason": "funding_window_not_elapsed"})
        return refs

    # EMPLOYER_LATE_CANCEL
    assert isinstance(evidence, EmployerLateCancelEvidence)
    if evidence.cancelled_at < assignment.accepted_at:
        raise ValidationFailed(details={"reason": "cancel_before_acceptance"})
    if evidence.shift_start_at <= assignment.accepted_at:
        raise ValidationFailed(details={"reason": "invalid_shift_window"})
    if evidence.cancelled_at <= evidence.shift_start_at - (
        dt.timedelta(hours=evidence.free_window_hours)
        if evidence.free_window_hours is not None
        else LATE_CANCEL_WINDOW
    ):
        raise ValidationFailed(details={"reason": "cancellation_not_late"})
    return refs


async def _resolve_weight(
    session: TransactionSession,
    *,
    kind: HonourEventType,
    role: str,
    user_id: uuid.UUID,
    resolved: _ResolvedScope,
    settings: SettingsReader,
    now: dt.datetime,
) -> int:
    if kind is HonourEventType.CORRECTION:
        assert resolved.original is not None
        return -int(resolved.original.effective_delta)
    if kind is HonourEventType.ADMIN_ADJUST:
        assert resolved.authorised_delta is not None
        return resolved.authorised_delta
    if kind in policy.FAIRNESS_ZERO_TYPES:
        # Mandatory zero-weight fairness policy: never penalised regardless of
        # configuration (service-level invariant).
        return 0
    if kind is HonourEventType.COMPLETED_WORK and role == "employer":
        # Employer-side completion keeps the business counter in sync; the
        # binding reward applies to the worker.
        return 0
    weight = await settings.get(policy.WEIGHT_SETTINGS[kind] or "")
    if type(weight) is not int or not -100 <= weight <= 100:
        raise ValidationFailed(details={"reason": "invalid_honour_weight"})
    if kind is HonourEventType.FAST_ACCEPT:
        limit = await settings.get("HONOUR_FAST_ACCEPT_DAILY_LIMIT")
        day_start, day_end = policy.local_day_bounds(now)
        used = await repo.rewarded_fast_accepts(session, user_id, day_start, day_end)
        if used >= int(limit):
            # The reward is capped per worker per local day; the occurrence is
            # still recorded with an authorised delta of zero.
            return 0
    return weight


async def apply_event(
    session: TransactionSession,
    *,
    user_id: uuid.UUID,
    role: str,
    event_type: HonourEventType | str,
    scope_type: str,
    scope_id: str,
    reason: str,
    actor_type: str,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
    settings: SettingsReader,
    evidence: dict[str, Any] | None = None,
    author_delta: int | None = None,
) -> AppliedEvent:
    """Apply one Honour event inside the caller's transaction (producer contract).

    ``author_delta`` is only honoured for ``admin_adjust``; every other delta
    resolves from typed policy settings, fairness invariants or the original
    event's applied effect. Replaying an already-recorded identity returns the
    original persisted outcome unchanged — a later settings change can never
    turn a replay into a new mutation or a conflict.
    """
    kind = _event_type(event_type)
    if role not in policy.ROLES or actor_type not in {"user", "admin", "system"}:
        raise ValidationFailed(details={"reason": "invalid_honour_actor"})
    if kind is not HonourEventType.ADMIN_ADJUST and author_delta is not None:
        raise ValidationFailed(details={"reason": "unexpected_author_delta"})
    clean_reason = _validate_reason(reason)
    try:
        typed = policy.parse_evidence(kind, evidence)
    except ValueError as exc:
        raise ValidationFailed(details={"reason": "invalid_evidence"}) from exc

    if role not in policy.EVENT_ROLES[kind]:
        raise ValidationFailed(details={"reason": "role_not_allowed_for_event"})

    try:
        key = policy.build_event_key(kind, scope_type, scope_id, user_id, role)
    except ValueError as exc:
        raise ValidationFailed(details={"reason": "invalid_honour_identity"}) from exc

    existing = await repo.event_by_key(session, key)
    if existing is not None:
        # A replay of the same durable identity returns the original persisted
        # outcome. Conflicting content under that identity is rejected; a
        # changed settings value alone is neither a conflict nor a new event.
        conflict = existing.reason != clean_reason
        if kind is HonourEventType.ADMIN_ADJUST and existing.delta != author_delta:
            conflict = True
        if conflict:
            raise Conflict(details={"reason": "conflicting_honour_event_payload"})
        return AppliedEvent(
            id=existing.id,
            event_type=existing.event_type,
            requested_delta=int(existing.delta),
            effective_delta=int(existing.effective_delta),
            score_before=int(existing.score_before),
            score_after=int(existing.score_after),
            sequence_no=int(existing.sequence_no),
            idempotency_key=existing.idempotency_key,
            duplicate=True,
        )

    await _load_subject(session, user_id, role)
    resolved = await _resolve_scope(
        session,
        kind=kind,
        role=role,
        user_id=user_id,
        scope_type=scope_type,
        scope_id=scope_id,
        evidence=typed,
        now=now,
    )
    if kind is HonourEventType.ADMIN_ADJUST:
        if type(author_delta) is not int or author_delta == 0:
            raise ValidationFailed(details={"reason": "invalid_adjust_delta"})
        cap_setting = await settings.get("HONOUR_ADMIN_ADJUST_MAX")
        cap = min(int(cap_setting), 10)
        if abs(author_delta) > cap:
            raise ValidationFailed(details={"reason": "adjust_delta_exceeds_cap"})
        resolved = _ResolvedScope(
            job_id=resolved.job_id,
            dispute_id=resolved.dispute_id,
            assignment_id=resolved.assignment_id,
            reverses_event_id=resolved.reverses_event_id,
            appeal_id=resolved.appeal_id,
            original=resolved.original,
            authorised_delta=author_delta,
        )

    profile = await repo.profile_for_update(session, user_id, role)
    if profile is None:
        raise ValidationFailed(details={"reason": "profile_placeholder_missing"})
    requested = await _resolve_weight(
        session,
        kind=kind,
        role=role,
        user_id=user_id,
        resolved=resolved,
        settings=settings,
        now=now,
    )
    if not -100 <= requested <= 100:
        raise ValidationFailed(details={"reason": "invalid_honour_weight"})

    sequence_no = await repo.next_sequence(session, user_id, role)
    score_before = int(profile.honour_score)
    score_after = policy.clamp(score_before + requested)
    effective = score_after - score_before

    event = HonourEvent(
        user_id=user_id,
        role=role,
        event_type=kind.value,
        delta=requested,
        effective_delta=effective,
        score_before=score_before,
        score_after=score_after,
        sequence_no=sequence_no,
        job_id=resolved.job_id,
        dispute_id=resolved.dispute_id,
        assignment_id=resolved.assignment_id,
        reverses_event_id=resolved.reverses_event_id,
        appeal_id=resolved.appeal_id,
        reason=clean_reason,
        actor_type=actor_type,
        actor_id=actor_id,
        idempotency_key=key,
        created_at=now,
    )
    repo.add_event(session, event)
    await session.flush()

    counter_name: str | None = policy.COUNTER_EFFECTS.get((kind, role))
    counter_delta = 1 if counter_name is not None else 0
    if kind is HonourEventType.CORRECTION and resolved.original is not None:
        counter_name = policy.COUNTER_EFFECTS.get(
            (
                _event_type(resolved.original.event_type),
                resolved.original.role,
            )
        )
        counter_delta = -1 if counter_name is not None else 0
    await repo.update_profile(
        session,
        user_id=user_id,
        role=role,
        score=score_after,
        label=policy.label_for(score_after),
        counter=counter_name,
        counter_delta=counter_delta,
    )

    account = await repo.account(session, user_id)
    language = account.language if account is not None else "en"
    # Corrections notify through the appeal-decision message (one accurate
    # decision notice instead of overlapping redundant messages).
    if kind is not HonourEventType.CORRECTION and effective != 0:
        repo.add_outbox(
            session,
            OutboxEvent(
                event_key=f"honour.score_changed:{key}",
                event_type="honour.score_changed",
                aggregate_type="honour_events",
                aggregate_id=event.id,
                payload={
                    "user_id": str(user_id),
                    "role": role,
                    "language": language,
                },
                next_attempt_at=now,
            ),
        )

    if actor_type == "admin":
        audit(
            session,
            actor=actor_id,
            action="honour.event_applied",
            entity="honour_events",
            target=event.id,
            now=now,
            reason=clean_reason,
            before={"score": score_before},
            after={"score": score_after, "event_type": kind.value, "delta": effective},
        )
    return AppliedEvent(
        id=event.id,
        event_type=kind.value,
        requested_delta=requested,
        effective_delta=effective,
        score_before=score_before,
        score_after=score_after,
        sequence_no=sequence_no,
        idempotency_key=key,
        duplicate=False,
    )


# --- appeal and adjustment entry points (TransactionSession cores) ----------


async def appeal_sla_seconds(settings: SettingsReader | None) -> int:
    """Configured appeal-overdue SLA (§15: the timer honours the setting).

    Falls back to the registry default (259200s = 72h) when no settings
    reader is supplied, mirroring the work-lifecycle defaults pattern.
    """
    if settings is None:
        from app.modules.reference.settings_registry import BY_KEY

        return int(BY_KEY["HONOUR_APPEAL_SLA_SECONDS"].default)
    return int(await settings.get("HONOUR_APPEAL_SLA_SECONDS"))


async def submit_appeal(
    session: TransactionSession,
    *,
    user_id: uuid.UUID,
    event_id: uuid.UUID,
    statement: str | None,
    now: dt.datetime,
    settings: SettingsReader | None = None,
) -> dict[str, Any]:
    """Worker appeal against one of the caller's eligible original events.

    Submission never changes the score. One review lifecycle per original
    event; corrections and pure diagnostic events are not appealable.
    """
    event = await repo.event_by_id(session, event_id)
    if event is None or event.user_id != user_id:
        # Cross-owner targets share the generic not-found response.
        raise NotFound()
    kind = _event_type(event.event_type)
    if kind in policy.NON_APPEALABLE_TYPES or event.reverses_event_id is not None:
        raise ValidationFailed(details={"reason": "event_not_appealable"})
    existing = await repo.appeal_for_event(session, event_id, lock=True)
    if existing is not None:
        raise Conflict(details={"reason": "appeal_already_exists"})
    if statement is not None:
        statement = statement.strip()
        if not statement or len(statement) > policy.STATEMENT_MAX_LENGTH:
            raise ValidationFailed(details={"reason": "invalid_appeal_statement"})
    appeal = HonourAppeal(
        honour_event_id=event.id,
        appellant_id=user_id,
        evidence={"statement": statement} if statement else None,
        state="open",
        created_at=now,
        updated_at=now,
    )
    repo.add_appeal(session, appeal)
    await session.flush()
    # Prompt 18 (M8) + §15: the appeal-overdue timer is scheduled atomically
    # with submission at the configured HONOUR_APPEAL_SLA_SECONDS deadline
    # (registry default 259200s = 72h). Deciding the appeal cancels it; the
    # handler only ever alerts, never decides.
    from app.modules.scheduler import service as scheduler_service

    await scheduler_service.schedule(
        session,
        action_type="HONOUR_APPEAL_OVERDUE",
        entity_type="honour_appeal",
        entity_id=appeal.id,
        run_at=now + dt.timedelta(seconds=await appeal_sla_seconds(settings)),
    )
    return {
        "id": str(appeal.id),
        "honour_event_id": str(event.id),
        "state": appeal.state,
        "submitted_at": now,
    }


async def _recheck_admin(
    session: TransactionSession,
    admin: AdminActor,
    *,
    target_user_id: uuid.UUID,
) -> None:
    """Recheck current administrator authority inside the mutation transaction.

    Mirrors the Prompt 06 review policy: attested reviewers only, and a linked
    actor may never review their own marketplace record. Identity association
    is authoritative (attested link), never inferred from names or email.
    """
    row = (
        await session.execute(select(AdminUser).where(AdminUser.id == admin.actor_id))
    ).scalar_one_or_none()
    if row is None or row.status != "active":
        raise Forbidden(details={"reason": "admin_not_enabled"})
    admin_permissions.require(str(row.role), admin_permissions.REVIEW)
    if not bool(row.review_identity_attested):
        raise Forbidden(details={"reason": "independent_reviewer_required"})
    if row.linked_user_id is not None and row.linked_user_id == target_user_id:
        raise Forbidden(details={"reason": "independent_reviewer_required"})


async def decide_appeal(
    session: TransactionSession,
    *,
    admin: AdminActor,
    appeal_id: uuid.UUID,
    decision: str,
    reason: str,
    now: dt.datetime,
    settings: SettingsReader,
) -> dict[str, Any]:
    """Authorised appeal decision. Approval commits its correction atomically."""
    if decision not in {"approve", "reject"}:
        raise ValidationFailed(details={"reason": "invalid_appeal_decision"})
    clean_reason = _validate_reason(reason)
    appeal = await repo.appeal_by_id(session, appeal_id, lock=True)
    if appeal is None:
        raise NotFound()
    if appeal.state not in {"open", "under_review"}:
        # A finally decided appeal never reopens automatically.
        raise Conflict(details={"reason": "appeal_already_decided"})
    await _recheck_admin(session, admin, target_user_id=appeal.appellant_id)
    event = await repo.event_by_id(session, appeal.honour_event_id)
    if event is None:
        raise ValidationFailed(details={"reason": "unknown_original_event"})

    previous_state = appeal.state
    appeal.state = "approved" if decision == "approve" else "rejected"
    appeal.reviewer_id = admin.actor_id
    appeal.reason = clean_reason
    appeal.decision_at = now
    # Prompt 18: a decided appeal is never overdue — cancel its timer in the
    # same transaction. Appeals seeded before Prompt 18 may have no action;
    # that absence is not an error (the handler would no-op on state anyway).
    from app.modules.scheduler import service as scheduler_service

    try:
        await scheduler_service.cancel(
            session,
            action_type="HONOUR_APPEAL_OVERDUE",
            entity_id=appeal.id,
            reason="appeal_decided",
            now=now,
        )
    except scheduler_service.InvalidActionStateError as exc:
        if exc.details.get("reason") != "no_such_action":
            raise

    correction: AppliedEvent | None = None
    if decision == "approve":
        correction = await apply_event(
            session,
            user_id=appeal.appellant_id,
            role=event.role,
            event_type=HonourEventType.CORRECTION,
            scope_type="honour_event",
            scope_id=str(event.id),
            reason=clean_reason,
            actor_type="admin",
            actor_id=admin.actor_id,
            now=now,
            settings=settings,
            evidence={
                "reverses_event_id": str(event.id),
                "appeal_id": str(appeal.id),
            },
        )

    account = await repo.account(session, appeal.appellant_id)
    language = account.language if account is not None else "en"
    repo.add_outbox(
        session,
        OutboxEvent(
            event_key=f"honour.appeal_decided:{appeal.id}",
            event_type="honour.appeal_decided",
            aggregate_type="honour_appeals",
            aggregate_id=appeal.id,
            payload={
                "user_id": str(appeal.appellant_id),
                "role": event.role,
                "state": appeal.state,
                "language": language,
            },
            next_attempt_at=now,
        ),
    )
    audit(
        session,
        actor=admin.actor_id,
        action="honour.appeal_decided",
        entity="honour_appeals",
        target=appeal.id,
        now=now,
        reason=clean_reason,
        before={"state": previous_state},
        after={
            "state": appeal.state,
            "correction_event_id": str(correction.id) if correction else None,
        },
    )
    return {
        "id": str(appeal.id),
        "state": appeal.state,
        "decision_at": now,
        "correction": (
            {
                "event_id": str(correction.id),
                "requested_delta": correction.requested_delta,
                "effective_delta": correction.effective_delta,
                "score_before": correction.score_before,
                "score_after": correction.score_after,
            }
            if correction
            else None
        ),
    }


async def admin_adjust(
    session: TransactionSession,
    *,
    admin: AdminActor,
    user_id: uuid.UUID,
    role: str,
    delta: int,
    reason: str,
    operation_ref: str,
    now: dt.datetime,
    settings: SettingsReader,
) -> AppliedEvent:
    """Bounded exceptional adjustment with a caller-scoped durable identity."""
    await _recheck_admin(session, admin, target_user_id=user_id)
    try:
        typed = policy.parse_evidence(
            HonourEventType.ADMIN_ADJUST, {"operation_ref": operation_ref}
        )
    except ValueError as exc:
        raise ValidationFailed(details={"reason": "invalid_evidence"}) from exc
    return await apply_event(
        session,
        user_id=user_id,
        role=role,
        event_type=HonourEventType.ADMIN_ADJUST,
        scope_type="admin_operation",
        scope_id=f"{admin.actor_id}.{operation_ref}",
        reason=reason,
        actor_type="admin",
        actor_id=admin.actor_id,
        now=now,
        settings=settings,
        evidence=typed.model_dump(),
        author_delta=delta,
    )


# --- history (owner-scoped read model) --------------------------------------


async def history(
    session: TransactionSession,
    *,
    user_id: uuid.UUID,
    role: str | None,
    cursor_token: str | None,
    limit: int,
    codec: Any,
    now: dt.datetime,
) -> dict[str, Any]:
    """Owner-scoped Honour history with a deterministic keyset page.

    Ordering is ``(created_at DESC, id DESC)`` across all visible role
    sequences, so a merged page can never skip or duplicate events. The cursor
    is bound to the caller, the purpose and the role filter. Only explicit
    allowlisted fields are returned; no ORM objects, evidence, admin notes or
    other user's data cross this boundary.
    """
    if role is not None and role not in policy.ROLES:
        raise ValidationFailed(details={"reason": "invalid_role_filter"})
    filters = {"purpose": "honour_history", "user_id": str(user_id), "role": role or "*"}
    before: tuple[dt.datetime, uuid.UUID] | None = None
    if cursor_token:
        cursor = codec.decode(cursor_token, filters=filters, now=now, caller=str(user_id))
        before = (cursor.created_at, cursor.row_id)

    rows = await repo.history_page(
        session, user_id=user_id, role=role, before=before, limit=limit + 1
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    appeals = await repo.appeal_states(session, [row.id for row in page])
    assignment_ids = [row.assignment_id for row in page if row.assignment_id is not None]
    assignment_jobs = await repo.assignment_jobs(session, assignment_ids)
    summaries = await repo.profile_summaries(session, user_id)

    items: list[dict[str, Any]] = []
    for row in page:
        if row.job_id is not None:
            job_id: uuid.UUID | None = row.job_id
        elif row.assignment_id is not None:
            job_id = assignment_jobs.get(row.assignment_id)
        else:
            job_id = None
        appeal = appeals.get(row.id)
        items.append(
            {
                "id": str(row.id),
                "event_type": row.event_type,
                "reason_code": f"honour.event.{row.event_type}",
                "reason": row.reason,
                "role": row.role,
                "requested_delta": int(row.delta),
                "effective_delta": int(row.effective_delta),
                "score_before": int(row.score_before),
                "score_after": int(row.score_after),
                "sequence_no": int(row.sequence_no),
                "job_id": str(job_id) if job_id else None,
                "assignment_id": str(row.assignment_id) if row.assignment_id else None,
                "dispute_id": str(row.dispute_id) if row.dispute_id else None,
                "reverses_event_id": (
                    str(row.reverses_event_id) if row.reverses_event_id else None
                ),
                "occurred_at": row.created_at,
                "appeal": ({"id": str(appeal["id"]), "state": appeal["state"]} if appeal else None),
            }
        )

    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = codec.encode(
            created_at=last.created_at,
            row_id=last.id,
            filters=filters,
            now=now,
            caller=str(user_id),
        )
    return {"scores": summaries, "items": items, "next_cursor": next_cursor, "has_more": has_more}
