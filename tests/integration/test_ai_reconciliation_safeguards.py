"""Prompt 19 §2/§5D owner-approved reconciliation safeguards, against real PostgreSQL.

Service-level tests: the transaction layer is real, the authorization layer is the route's
concern and is covered by ``test_ai_reconciliation_http.py``.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.core.errors import Conflict, ValidationFailed
from app.core.uow import UnitOfWork
from app.db.models.ai import AIReservation
from app.db.models.trust_ops import AuditLog
from app.modules.ai import budget, reconciliation
from app.modules.ai.budget import AIUnavailableError
from sqlalchemy import func, select

from tests.integration.test_ai_budget import NOW, _counter, _reserve
from tests.integration.test_ai_reconciliation_http import _unknown_reservation

pytestmark = pytest.mark.integration

ADMIN = uuid.UUID("00000000-0000-4000-8000-00000000d001")
BILLING = "PROVIDER_BILLING_RECORD"
NOT_BILLED = "PROVEN_NOT_BILLED"
REF = "invoice-ref-000001"


async def _decide(sessionmaker: Any, reservation_id: uuid.UUID, **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "decision": "committed",
        "evidence_kind": BILLING,
        "evidence_ref": REF,
        "actual_micro_inr": 10_000,
        "reason": "billing record reviewed",
    }
    kwargs.update(overrides)
    async with UnitOfWork(sessionmaker) as uow:
        return await reconciliation.reconcile(
            uow.session,
            actor=ADMIN,
            reservation_id=reservation_id,
            now=NOW,
            **kwargs,
        )


async def _audit(sessionmaker: Any, action: str) -> int:
    async with UnitOfWork(sessionmaker) as uow:
        count = await uow.session.raw.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == action)
        )
    return int(count or 0)


async def _reservation(sessionmaker: Any, reservation_id: uuid.UUID) -> AIReservation:
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(AIReservation, reservation_id)
        return row


async def test_identical_decision_replay_is_inert_and_conflicting_replay_is_refused(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid = await _unknown_reservation(sessionmaker)
    first = await _decide(sessionmaker, rid)
    assert first["state"] == "committed" and first["replayed"] is False
    counter_after_first = await _counter(sessionmaker, budget.GLOBAL)

    again = await _decide(sessionmaker, rid)
    assert again["replayed"] is True
    assert await _audit(sessionmaker, reconciliation.DECISION_ACTION) == 1
    assert await _counter(sessionmaker, budget.GLOBAL) == counter_after_first

    with pytest.raises(Conflict):
        await _decide(
            sessionmaker, rid, decision="released", evidence_kind=NOT_BILLED, actual_micro_inr=None
        )
    assert (await _reservation(sessionmaker, rid)).state == "committed"
    assert await _audit(sessionmaker, reconciliation.DECISION_ACTION) == 1


async def test_decision_audit_carries_before_and_after_provenance(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid = await _unknown_reservation(sessionmaker)
    await _decide(sessionmaker, rid, actual_micro_inr=5_000)
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.raw.execute(
                select(AuditLog).where(AuditLog.action == reconciliation.DECISION_ACTION)
            )
        ).scalar_one()
    assert row.actor_id == ADMIN
    assert row.reason == "billing record reviewed"
    assert row.before["state"] == "unknown" and row.before["reserved_micro_inr"] > 0
    assert row.after["state"] == "committed"
    assert row.after["financial_effect"] == {"committed_micro_inr": 5_000, "released_micro_inr": 0}
    assert row.after["counters"]["global"]["unknown"] == 0


async def test_authoritative_charge_above_reservation_is_preserved_not_clamped(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid = await _unknown_reservation(sessionmaker)
    reserved = int((await _reservation(sessionmaker, rid)).reserved_micro_inr)
    before = await _counter(sessionmaker, budget.GLOBAL)

    outcome = await _decide(sessionmaker, rid, actual_micro_inr=reserved + 1)
    assert outcome == {
        "reservation_id": rid,
        "state": "unknown",
        "discrepancy": True,
        "replayed": False,
    }
    row = await _reservation(sessionmaker, rid)
    assert row.state == "unknown" and row.actual_micro_inr is None
    assert await _counter(sessionmaker, budget.GLOBAL) == before  # no commit, no release
    assert await _audit(sessionmaker, reconciliation.DISCREPANCY_ACTION) == 1
    assert await _audit(sessionmaker, reconciliation.DECISION_ACTION) == 0

    # A replayed identical discrepancy records nothing new.
    again = await _decide(sessionmaker, rid, actual_micro_inr=reserved + 1)
    assert again["replayed"] is True
    assert await _audit(sessionmaker, reconciliation.DISCREPANCY_ACTION) == 1


async def test_open_discrepancy_blocks_new_admission_until_resolved(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid = await _unknown_reservation(sessionmaker)
    reserved = int((await _reservation(sessionmaker, rid)).reserved_micro_inr)
    await _decide(sessionmaker, rid, actual_micro_inr=reserved + 1)
    with pytest.raises(AIUnavailableError) as info:
        await _reserve(sessionmaker, key=f"blocked-{uuid.uuid4()}")
    assert info.value.details["reason"] == "open_discrepancy"


async def test_evidence_must_match_decision_and_be_opaque(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid = await _unknown_reservation(sessionmaker)
    with pytest.raises(ValidationFailed):
        await _decide(sessionmaker, rid, evidence_kind=NOT_BILLED)
    with pytest.raises(ValidationFailed):
        await _decide(sessionmaker, rid, evidence_ref="https://billing.example/inv?sig=abc")
    with pytest.raises(ValidationFailed):
        await _decide(sessionmaker, rid, evidence_ref="has space here")
    row = await _reservation(sessionmaker, rid)
    assert row.state == "unknown"
    assert await _audit(sessionmaker, reconciliation.DECISION_ACTION) == 0


async def test_proven_not_billed_release_is_credited_once_and_replay_is_inert(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid = await _unknown_reservation(sessionmaker)
    released = await _decide(
        sessionmaker,
        rid,
        decision="released",
        evidence_kind=NOT_BILLED,
        evidence_ref="no-charge-0001",
        actual_micro_inr=None,
    )
    assert released["state"] == "released"
    counter = await _counter(sessionmaker, budget.GLOBAL)
    again = await _decide(
        sessionmaker,
        rid,
        decision="released",
        evidence_kind=NOT_BILLED,
        evidence_ref="no-charge-0001",
        actual_micro_inr=None,
    )
    assert again["replayed"] is True
    assert await _counter(sessionmaker, budget.GLOBAL) == counter
    assert await _audit(sessionmaker, reconciliation.DECISION_ACTION) == 1
