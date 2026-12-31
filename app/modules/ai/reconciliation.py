"""Authorized resolution of UNKNOWN AI reservations (Prompt 19 §5D, owner-approved §2).

The accounting rules live in ``budget.reconcile_unknown``. This layer adds the owner-approved
safeguards (DECISIONS.md D-19-B):

* Evidence kind must match the decision: ``PROVIDER_BILLING_RECORD`` commits authoritative
  verified expenditure; ``PROVEN_NOT_BILLED`` releases only on reliable proof of no charge.
* The evidence reference is an opaque, attributable identifier. URLs, paths and free text are
  refused. No raw billing document or credential is accepted or logged.
* Provenance: the before-and-after state, counters, price version and the unknown attempt number
  are recorded in the immutable audit row together with the admin, reason and decision time.
* An authoritative charge above the reservation is never clamped. It is preserved as a durable
  discrepancy audit row and the reservation stays UNKNOWN. The discrepancy row is written and
  returned normally (not raised) so that it survives the transaction, and budget admission is
  refused while any open discrepancy exists.
* Replay: an identical decision on an already-decided reservation is inert and records nothing.
  A conflicting decision is refused. Durable audit rows make this hold after HTTP idempotency
  records expire.

Not evidence of non-billing (refused by construction): timeout, lost response, missing callback,
outage, age, month rollover, pricing expiry, administrator assumption, or unverified free text.

Reconciliation is accounting, not a provider call, so it works while AI is disabled.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from typing import Any, Literal

from sqlalchemy import select

from app.core.errors import Conflict, ValidationFailed
from app.core.uow import TransactionSession
from app.db.models.ai import AIReservation
from app.db.models.trust_ops import AuditLog
from app.modules.admin_auth.audit import audit as admin_audit
from app.modules.ai import budget, repository

Decision = Literal["committed", "released"]
DECISION_ACTION = "ai.reconcile_unknown"
DISCREPANCY_ACTION = "ai.reconcile_discrepancy"

# The only evidence kind each decision may cite. A mismatch is refused, never coerced.
EVIDENCE_KIND_FOR: dict[Decision, str] = {
    "committed": "PROVIDER_BILLING_RECORD",
    "released": "PROVEN_NOT_BILLED",
}


def _invalid(field: str, reason: str) -> ValidationFailed:
    return ValidationFailed(details={"errors": [{"field": field, "reason": reason}]})


_OPAQUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$")


def is_opaque_reference(value: str) -> bool:
    """An attributable identifier only: no scheme, path, query, whitespace or free text."""
    return bool(_OPAQUE.match(value)) and "://" not in value


async def _decisions(session: TransactionSession, reservation_id: uuid.UUID) -> list[AuditLog]:
    rows = await session.execute(
        select(AuditLog)
        .where(AuditLog.entity_id == reservation_id, AuditLog.action == DECISION_ACTION)
        .order_by(AuditLog.created_at)
    )
    return list(rows.scalars().all())


def _same_decision(
    recorded: dict[str, Any],
    *,
    decision: str,
    evidence_kind: str,
    evidence_ref: str,
    actual: int | None,
) -> bool:
    return bool(
        recorded.get("decision") == decision
        and recorded.get("evidence_kind") == evidence_kind
        and recorded.get("evidence_ref") == evidence_ref
        and recorded.get("actual_micro_inr") == actual
    )


async def _discrepancies(session: TransactionSession, reservation_id: uuid.UUID) -> list[AuditLog]:
    rows = await session.execute(
        select(AuditLog).where(
            AuditLog.entity_id == reservation_id, AuditLog.action == DISCREPANCY_ACTION
        )
    )
    return list(rows.scalars().all())


async def _counters(session: TransactionSession, reservation: AIReservation) -> dict[str, Any]:
    return {
        scope: await repository.counters_snapshot(session, reservation.period_key, scope)
        for scope in (budget.GLOBAL, reservation.feature)
    }


async def reconcile(
    session: TransactionSession,
    *,
    actor: uuid.UUID,
    reservation_id: uuid.UUID,
    decision: Decision,
    evidence_kind: str,
    evidence_ref: str,
    actual_micro_inr: int | None,
    reason: str,
    now: dt.datetime,
) -> dict[str, Any]:
    if EVIDENCE_KIND_FOR.get(decision) != evidence_kind:
        raise _invalid("evidence_kind", "does_not_match_decision")
    if not is_opaque_reference(evidence_ref):
        raise _invalid("evidence_ref", "must_be_opaque_identifier")
    if not reason.strip():
        raise _invalid("reason", "required")

    reservation = await repository.reservation_for_update(session, reservation_id)
    if reservation.state != "unknown":
        # Already decided: only an identical decision is inert. Anything else is refused.
        recorded = await _decisions(session, reservation_id)
        if recorded and _same_decision(
            recorded[-1].after or {},
            decision=decision,
            evidence_kind=evidence_kind,
            evidence_ref=evidence_ref,
            actual=actual_micro_inr,
        ):
            return {"reservation_id": reservation_id, "state": reservation.state, "replayed": True}
        raise Conflict(details={"reason": "decision_already_recorded", "state": reservation.state})

    reserved = int(reservation.reserved_micro_inr)
    if decision == "committed" and actual_micro_inr is not None and actual_micro_inr > reserved:
        # Preserve, never clamp. Return normally so the discrepancy row is committed. An identical
        # replayed discrepancy is inert, so the finding is recorded exactly once.
        for prior in await _discrepancies(session, reservation_id):
            if (prior.after or {}).get("evidence_ref") == evidence_ref and (prior.after or {}).get(
                "actual_micro_inr"
            ) == actual_micro_inr:
                return {
                    "reservation_id": reservation_id,
                    "state": "unknown",
                    "discrepancy": True,
                    "replayed": True,
                }
        admin_audit(
            session,
            actor=actor,
            action=DISCREPANCY_ACTION,
            entity="ai_reservation",
            target=reservation_id,
            now=now,
            reason="authoritative_charge_exceeds_reservation",
            before={"state": "unknown", "reserved_micro_inr": reserved},
            after={
                "evidence_kind": evidence_kind,
                "evidence_ref": evidence_ref,
                "actual_micro_inr": actual_micro_inr,
                "provider_price_version_id": str(reservation.price_version_id),
            },
        )
        await session.flush()
        return {
            "reservation_id": reservation_id,
            "state": "unknown",
            "discrepancy": True,
            "replayed": False,
        }

    before = {
        "state": "unknown",
        "reserved_micro_inr": reserved,
        "price_version_id": str(reservation.price_version_id),
        "counters": await _counters(session, reservation),
    }
    result = await budget.reconcile_unknown(
        session,
        reservation_id=reservation_id,
        decision=decision,
        actual_micro_inr=actual_micro_inr,
        now=now,
    )
    if decision == "committed":
        effect = {"committed_micro_inr": int(actual_micro_inr or 0), "released_micro_inr": 0}
    else:
        effect = {"committed_micro_inr": 0, "released_micro_inr": reserved}
    admin_audit(
        session,
        actor=actor,
        action=DECISION_ACTION,
        entity="ai_reservation",
        target=reservation_id,
        now=now,
        reason=reason.strip(),
        before=before,
        after={
            "state": result["state"],
            "decision": decision,
            "evidence_kind": evidence_kind,
            "evidence_ref": evidence_ref,
            "actual_micro_inr": actual_micro_inr,
            "financial_effect": effect,
            "counters": await _counters(session, reservation),
        },
    )
    return {"reservation_id": result["reservation_id"], "state": result["state"], "replayed": False}


async def open_discrepancies(session: TransactionSession) -> list[dict[str, Any]]:
    """Discrepancies whose reservation is still UNKNOWN. Surfaced for authorized review."""
    rows = await session.execute(
        select(AuditLog, AIReservation)
        .join(AIReservation, AIReservation.id == AuditLog.entity_id)
        .where(AuditLog.action == DISCREPANCY_ACTION, AIReservation.state == "unknown")
        .order_by(AuditLog.created_at)
    )
    return [
        {
            "reservation_id": reservation.id,
            "feature": reservation.feature,
            "reserved_micro_inr": int(reservation.reserved_micro_inr),
            "recorded": entry.after or {},
        }
        for entry, reservation in rows.all()
    ]
