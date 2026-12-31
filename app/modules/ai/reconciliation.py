"""Authorized resolution of UNKNOWN AI reservations (Prompt 19 §5D).

The accounting rules live in ``budget.reconcile_unknown``; this layer adds the decision
record that the route requires: a mandatory reason, a typed evidence kind bound to the
decision, and a mandatory audit row. An UNKNOWN reservation is never released without
provider evidence that nothing was billed, and never committed without billing evidence
for the exact actual amount.

Reconciliation is accounting, not a provider call, so it is available even when
``AI_ENABLED`` is false or a feature is switched off. Disabling AI must never leave
UNKNOWN capacity stranded.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Literal

from app.core.errors import ValidationFailed
from app.core.uow import TransactionSession
from app.modules.admin_auth.audit import audit as admin_audit
from app.modules.ai import budget

Decision = Literal["committed", "released"]

# The only evidence kind each decision may cite. A mismatch is refused, never coerced.
EVIDENCE_KIND_FOR: dict[Decision, str] = {
    "committed": "PROVIDER_BILLING_RECORD",
    "released": "PROVEN_NOT_BILLED",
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
        raise ValidationFailed(
            details={"errors": [{"field": "evidence_kind", "reason": "does_not_match_decision"}]}
        )
    if not reason.strip():
        raise ValidationFailed(details={"errors": [{"field": "reason", "reason": "required"}]})
    result = await budget.reconcile_unknown(
        session,
        reservation_id=reservation_id,
        decision=decision,
        actual_micro_inr=actual_micro_inr,
        now=now,
    )
    admin_audit(
        session,
        actor=actor,
        action="ai.reconcile_unknown",
        entity="ai_reservation",
        target=reservation_id,
        now=now,
        reason=reason.strip(),
        before={"state": "unknown"},
        after={
            "state": result["state"],
            "decision": decision,
            "evidence_kind": evidence_kind,
            "evidence_ref": evidence_ref,
            "actual_micro_inr": actual_micro_inr,
        },
    )
    return {"reservation_id": result["reservation_id"], "state": result["state"]}
