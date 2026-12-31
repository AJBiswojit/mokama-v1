"""Owner-approved resolution of AI accounting discrepancies (Prompt 19 §2, owner decision).

An authoritative provider charge above a reservation is recorded by ``reconciliation.reconcile`` as
an immutable discrepancy and is never clamped. This module resolves it through an explicit two-
person process that reuses the existing ``AdminActionApproval`` machinery.

Outcomes (every decision is evidence-bound and attributable):

* ``VERIFIED_ACTUAL_CHARGE``: the independently verified amount equals the reported amount. The
  complete cost is recorded. Capacity still available in the budget is committed; the excess becomes
  an explicit counter overrun. Nothing is clamped and the excess is never recorded as a refund.
* ``VERIFIED_CORRECTED_CHARGE``: an authoritative amount that differs from the reported amount. It
  becomes the recorded authoritative cost. The reported amount stays in the immutable discrepancy
  row.
* ``VERIFIED_NOT_BILLED``: verified non-billing evidence (``PROVEN_NOT_BILLED``) releases the
  reservation's own exposure. It is refused when a billed amount is already recorded, because that
  is contradictory. No amount is recorded and nothing is refunded.
* ``UNRESOLVED``: acknowledgement only. It establishes no economic resolution.

Proposals change no balances. A rejected, expired or stale proposal changes no balances. A material
change after proposal invalidates execution: the payload carries a digest of the reservation, price
version, attempt and counter state, and execution recomputes and compares it.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import select

from app.core.errors import Conflict, Forbidden, ValidationFailed
from app.core.idempotency import canonical_body
from app.core.security import sha256_hex
from app.core.uow import TransactionSession
from app.db.models.ai import AIReservation
from app.db.models.identity import AdminActionApproval
from app.db.models.trust_ops import AuditLog
from app.modules.admin_auth.audit import audit as admin_audit
from app.modules.admin_auth.permissions import AI_RECONCILE
from app.modules.admin_console import approvals
from app.modules.ai import budget, reconciliation, repository

OPERATION = "ai_discrepancy_resolution"
TARGET_TYPE = "ai_reservation"
PROPOSED_ACTION = "ai.discrepancy_resolution_proposed"
DECIDED_ACTION = "ai.discrepancy_resolution_decided"
OUTCOMES: tuple[str, ...] = (
    "VERIFIED_ACTUAL_CHARGE",
    "VERIFIED_CORRECTED_CHARGE",
    "VERIFIED_NOT_BILLED",
    "UNRESOLVED",
)


def _optional_str(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    if value is None or isinstance(value, str):
        return value
    raise ValueError(f"decision payload field {key} must be text or null")


def _optional_int(payload: dict[str, object], key: str) -> int | None:
    value = payload.get(key)
    if value is None:
        return None
    return _payload_int(payload, key)


def _payload_int(payload: dict[str, object], key: str, *, default: int | None = None) -> int:
    """Read an integer from a stored decision payload. Anything else is corrupt, never guessed."""
    value = payload.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"decision payload field {key} must be an integer")
    return value


def _invalid(field: str, reason: str) -> ValidationFailed:
    return ValidationFailed(details={"errors": [{"field": field, "reason": reason}]})


async def _recorded_billed_amount(
    session: TransactionSession, reservation_id: uuid.UUID
) -> int | None:
    """The authoritative amount first reported, from the immutable discrepancy row, if any."""
    row = (
        (
            await session.raw.execute(
                select(AuditLog)
                .where(
                    AuditLog.entity_type == "ai_reservation",
                    AuditLog.entity_id == reservation_id,
                    AuditLog.action == reconciliation.DISCREPANCY_ACTION,
                )
                .order_by(AuditLog.created_at)
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        return None
    return int((row.after or {})["actual_micro_inr"])


async def _reported_amount(session: TransactionSession, reservation_id: uuid.UUID) -> int:
    amount = await _recorded_billed_amount(session, reservation_id)
    if amount is None:
        raise Conflict(details={"reason": "no_open_discrepancy"})
    return amount


async def _counters(session: TransactionSession, reservation: AIReservation) -> dict[str, Any]:
    return {
        scope: await repository.counters_snapshot(session, reservation.period_key, scope)
        for scope in (budget.GLOBAL, reservation.feature)
    }


async def _build_payload(
    session: TransactionSession,
    reservation: AIReservation,
    *,
    outcome: str,
    evidence_kind: str | None,
    evidence_ref: str | None,
    verified_micro_inr: int | None,
) -> dict[str, Any]:
    price = await repository.price_row(session, reservation.price_version_id)
    attempts = await repository.attempts_for(session, reservation.id)
    unknown = [a for a in attempts if a.state == "unknown"]
    material = [
        str(reservation.id),
        reservation.state,
        int(reservation.reserved_micro_inr),
        str(reservation.price_version_id),
        await _counters(session, reservation),
    ]
    return {
        "reservation_id": str(reservation.id),
        "outcome": outcome,
        "evidence_kind": evidence_kind,
        "evidence_ref": evidence_ref,
        "provider": price.provider,
        "model": price.model,
        "price_version_id": str(reservation.price_version_id),
        "attempt_no": unknown[0].attempt_no if unknown else None,
        "reserved_micro_inr": int(reservation.reserved_micro_inr),
        "reported_micro_inr": await _recorded_billed_amount(session, reservation.id),
        "verified_micro_inr": verified_micro_inr,
        "accounting_digest": sha256_hex(canonical_body(material)),
    }


def _validate(
    outcome: str,
    evidence_kind: str | None,
    evidence_ref: str | None,
    verified: int | None,
    reason: str,
    reported: int | None,
) -> None:
    if outcome not in OUTCOMES:
        raise _invalid("outcome", "invalid")
    if not reason.strip():
        raise _invalid("reason", "required")
    if outcome == "UNRESOLVED":
        if evidence_kind is not None or evidence_ref is not None or verified is not None:
            raise _invalid("outcome", "acknowledgement_takes_no_evidence")
        return
    if outcome == "VERIFIED_NOT_BILLED":
        if evidence_kind != "PROVEN_NOT_BILLED":
            raise _invalid("evidence_kind", "does_not_match_outcome")
        if evidence_ref is None or not reconciliation.is_opaque_reference(evidence_ref):
            raise _invalid("evidence_ref", "must_be_opaque_identifier")
        if verified is not None:
            raise _invalid("verified_micro_inr", "forbidden")
        return
    if reported is None:
        raise Conflict(details={"reason": "no_open_discrepancy"})
    if evidence_kind != "PROVIDER_BILLING_RECORD":
        raise _invalid("evidence_kind", "does_not_match_outcome")
    if evidence_ref is None or not reconciliation.is_opaque_reference(evidence_ref):
        raise _invalid("evidence_ref", "must_be_opaque_identifier")
    if verified is None or verified < 0:
        raise _invalid("verified_micro_inr", "required")
    if outcome == "VERIFIED_ACTUAL_CHARGE" and verified != reported:
        raise _invalid("verified_micro_inr", "must_equal_reported_for_actual_charge")
    if outcome == "VERIFIED_CORRECTED_CHARGE" and verified == reported:
        raise _invalid("verified_micro_inr", "must_differ_from_reported_for_correction")


async def propose(
    session: TransactionSession,
    *,
    maker: uuid.UUID,
    reservation_id: uuid.UUID,
    outcome: str,
    evidence_kind: str | None,
    evidence_ref: str | None,
    verified_micro_inr: int | None,
    reason: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Create a pending, checkable proposal. Changes no balances."""
    await approvals.current_approver(session, maker, AI_RECONCILE)
    reservation = await repository.reservation_for_update(session, reservation_id)
    if reservation.state != "unknown":
        raise Conflict(details={"reason": "not_unknown", "state": reservation.state})
    billed = await _recorded_billed_amount(session, reservation_id)
    if outcome == "VERIFIED_NOT_BILLED" and billed is not None:
        # A billed amount is already on record: "not billed" would contradict it.
        raise Conflict(details={"reason": "contradictory_evidence_billed_amount_recorded"})
    _validate(outcome, evidence_kind, evidence_ref, verified_micro_inr, reason, billed)
    payload = await _build_payload(
        session,
        reservation,
        outcome=outcome,
        evidence_kind=evidence_kind,
        evidence_ref=evidence_ref,
        verified_micro_inr=verified_micro_inr,
    )
    approval = approvals.propose(
        session,
        operation=OPERATION,
        target_type=TARGET_TYPE,
        target=reservation_id,
        payload=payload,
        maker=maker,
        reason=reason.strip(),
        now=now,
    )
    await session.flush()
    admin_audit(
        session,
        actor=maker,
        action=PROPOSED_ACTION,
        entity="ai_reservation",
        target=reservation_id,
        now=now,
        reason=reason.strip(),
        after={"approval_id": str(approval.id), "outcome": outcome},
    )
    return {
        "approval_id": str(approval.id),
        "state": approval.state,
        "expires_at": approval.expires_at.isoformat(),
    }


async def decide(
    session: TransactionSession,
    *,
    checker: uuid.UUID,
    approval_id: uuid.UUID,
    accept: bool,
    now: dt.datetime,
) -> dict[str, Any]:
    """Independent checker decision. Acceptance executes exactly once, or changes nothing."""
    row = (
        await session.raw.execute(
            select(AdminActionApproval)
            .where(
                AdminActionApproval.id == approval_id,
                AdminActionApproval.operation_type == OPERATION,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise Conflict(details={"reason": "unknown_approval"})
    await approvals.current_approver(session, checker, AI_RECONCILE)
    if row.state == "executed" and row.checker_admin_id == checker:
        # An identical confirmation after execution is economically inert.
        return {"approval_id": str(approval_id), "state": "executed", "replayed": True}
    if row.state != "pending" or row.expires_at <= now:
        raise Conflict(details={"reason": "not_pending_or_expired", "state": row.state})
    if checker == row.maker_admin_id:
        raise Forbidden()

    payload = dict(row.approved_payload or {})
    reservation = await repository.reservation_for_update(session, row.target_id)
    current = await _build_payload(
        session,
        reservation,
        outcome=str(payload["outcome"]),
        evidence_kind=_optional_str(payload, "evidence_kind"),
        evidence_ref=_optional_str(payload, "evidence_ref"),
        verified_micro_inr=_optional_int(payload, "verified_micro_inr"),
    )
    if current != payload:
        # Material change after proposal: nothing executes and the proposal stays pending.
        raise Conflict(details={"reason": "stale_proposal"})

    if not accept:
        await approvals.check(session, row, checker, AI_RECONCILE, accept=False)
        admin_audit(
            session,
            actor=checker,
            action=DECIDED_ACTION,
            entity="ai_reservation",
            target=reservation.id,
            now=now,
            reason="rejected",
            after={"approval_id": str(approval_id), "decision": "rejected"},
        )
        return {"approval_id": str(approval_id), "state": "rejected", "replayed": False}

    outcome = str(payload["outcome"])
    before = await _counters(session, reservation)
    effect = {"committed_micro_inr": 0, "overrun_micro_inr": 0}
    await approvals.check(session, row, checker, AI_RECONCILE, accept=True)
    # Flush the approved state before execution, so the database sees two legal transitions
    # (pending to approved, then approved to executed) rather than one illegal jump.
    await session.flush()
    if outcome == "VERIFIED_NOT_BILLED":
        # Verified non-billing: release only this reservation's own UNKNOWN and reserved amounts.
        await budget.reconcile_unknown(
            session,
            reservation_id=reservation.id,
            decision="released",
            actual_micro_inr=None,
            now=now,
        )
        effect = {"committed_micro_inr": 0, "overrun_micro_inr": 0}
    elif outcome != "UNRESOLVED":
        authoritative = _payload_int(payload, "verified_micro_inr")
        effect = await _settle(session, reservation, authoritative, now)
    await approvals.consume(session, row, checker, AI_RECONCILE, now)
    reserved = _payload_int(payload, "reserved_micro_inr")
    # An UNRESOLVED acknowledgement stores no verified amount: null is recorded as null, not zero.
    verified = _optional_int(payload, "verified_micro_inr")
    admin_audit(
        session,
        actor=checker,
        action=DECIDED_ACTION,
        entity="ai_reservation",
        target=reservation.id,
        now=now,
        reason=row.reason,
        before={"state": "unknown", "reserved_micro_inr": reserved, "counters": before},
        after={
            "approval_id": str(approval_id),
            "decision": "accepted",
            "outcome": outcome,
            "reported_micro_inr": payload["reported_micro_inr"],
            "verified_micro_inr": payload["verified_micro_inr"],
            "excess_over_reservation_micro_inr": (
                None if verified is None else max(0, verified - reserved)
            ),
            "evidence_kind": payload["evidence_kind"],
            "evidence_ref": payload["evidence_ref"],
            "provider": payload["provider"],
            "model": payload["model"],
            "price_version_id": payload["price_version_id"],
            "attempt_no": payload["attempt_no"],
            "financial_effect": effect,
            "counters": await _counters(session, reservation),
        },
    )
    return {
        "approval_id": str(approval_id),
        "state": "executed",
        "outcome": outcome,
        "replayed": False,
    }


async def _settle(
    session: TransactionSession, reservation: AIReservation, authoritative: int, now: dt.datetime
) -> dict[str, int]:
    """Record the complete authoritative cost.

    Committed takes available capacity first; the rest is overrun. Per scope, committed plus
    overrun increases by exactly ``authoritative``. The reserved and unknown amounts are released
    exactly once. The database CHECK constraints refuse any overspend.
    """
    reserved = int(reservation.reserved_micro_inr)
    scopes = [budget.GLOBAL, reservation.feature]
    counters = await repository.lock_counters(session, reservation.period_key, scopes)
    split: dict[str, dict[str, int]] = {}
    for scope in scopes:
        row = counters[scope]
        reserved_after = int(row.reserved_micro_inr) - reserved
        available = (
            int(row.limit_micro_inr)
            - int(row.committed_micro_inr)
            - reserved_after
            - int(row.overrun_micro_inr)
        )
        within = min(authoritative, max(available, 0))
        row.reserved_micro_inr = reserved_after
        row.unknown_micro_inr = int(row.unknown_micro_inr) - reserved
        row.committed_micro_inr = int(row.committed_micro_inr) + within
        row.overrun_micro_inr = int(row.overrun_micro_inr) + (authoritative - within)
        row.updated_at = now
        split[scope] = {"committed": within, "overrun": authoritative - within}
    reservation.state = "committed"
    reservation.actual_micro_inr = min(authoritative, reserved)
    reservation.authoritative_micro_inr = authoritative
    reservation.decided_at = now
    reservation.updated_at = now
    await session.flush()
    return {
        "committed_micro_inr": split[budget.GLOBAL]["committed"],
        "overrun_micro_inr": split[budget.GLOBAL]["overrun"],
    }
