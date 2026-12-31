"""Owner-approved AI discrepancy resolution against real PostgreSQL (Prompt 19 section 2).

Money is exact micro-INR. Monthly budget is ₹2,000, prior committed ₹1,990, reservation ₹10
(``Bound(input_tokens=1_000_000)`` at the introductory ₹10 per million), actual ₹15. The prior
committed amount is seeded on the global counter as fixture state, after the real admission creates
the counter row.
Every resolution goes through the real two-person approval.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict, Forbidden, ValidationFailed
from app.core.uow import UnitOfWork
from app.db.models.ai import AIReservation
from app.db.models.identity import AdminActionApproval, AdminUser
from app.db.models.trust_ops import AuditLog
from app.modules.ai import budget, discrepancy, reconciliation
from app.modules.ai.budget import AIUnavailableError, Bound
from sqlalchemy import func, select, text

from tests.integration.test_ai_budget import FP, NOW, _counter, _reserve, _seed_prices

pytestmark = pytest.mark.integration

INR = 1_000_000  # micro-INR per rupee
BILLING = "PROVIDER_BILLING_RECORD"
TEN_INR_BOUND = Bound(input_tokens=1_000_000, output_tokens=0)  # ₹10 at ₹10 per 1M input tokens
REF = "billing-record-000001"


async def _admin(sessionmaker: Any, role: str = "super_admin") -> uuid.UUID:
    actor = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            AdminUser(
                id=actor,
                email=f"{actor}@example.test",
                full_name="Reconciliation Admin",
                role=role,
                password_hash="x" * 60,
                totp_enabled=True,
                review_identity_attested=True,
            )
        )
    return actor


async def _seed_global_committed(sessionmaker: Any, micro: int) -> None:
    """Fixture state: prior committed spend on the global counter (no reservation behind it)."""
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.raw.execute(
            text(
                "UPDATE ai_budget_counters SET committed_micro_inr = :c "
                "WHERE period_key = '2026-12' AND scope = 'global'"
            ),
            {"c": micro},
        )


async def _admit_unknown(sessionmaker: Any, *, key: str, seed: bool = True) -> uuid.UUID:
    if seed:
        await _seed_prices(sessionmaker)
    res = await _reserve(sessionmaker, key=key, bound=TEN_INR_BOUND)
    async with UnitOfWork(sessionmaker) as uow:
        attempt = await budget.begin_attempt(
            uow.session, reservation_id=res["id"], fingerprint=FP, now=NOW
        )
    async with UnitOfWork(sessionmaker) as uow:
        await budget.record_unknown(uow.session, attempt_id=attempt["attempt_id"], now=NOW)
    rid: uuid.UUID = res["id"]
    return rid


async def _report(sessionmaker: Any, rid: uuid.UUID, actual: int, admin: uuid.UUID) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        outcome = await reconciliation.reconcile(
            uow.session,
            actor=admin,
            reservation_id=rid,
            decision="committed",
            evidence_kind=BILLING,
            evidence_ref=REF,
            actual_micro_inr=actual,
            reason="provider billing record received",
            now=NOW,
        )
    assert outcome["discrepancy"] is True


async def _propose(sessionmaker: Any, maker: uuid.UUID, rid: uuid.UUID, **kw: Any) -> str:
    params: dict[str, Any] = {
        "outcome": "VERIFIED_ACTUAL_CHARGE",
        "evidence_kind": BILLING,
        "evidence_ref": "billing-verified-0001",
        "verified_micro_inr": 15 * INR,
        "reason": "independent verification of billing record",
    }
    params.update(kw)
    async with UnitOfWork(sessionmaker) as uow:
        result = await discrepancy.propose(
            uow.session, maker=maker, reservation_id=rid, now=NOW, **params
        )
    return str(result["approval_id"])


async def _decide(
    sessionmaker: Any,
    checker: uuid.UUID,
    approval_id: str,
    *,
    accept: bool = True,
    now: dt.datetime = NOW,
) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        return await discrepancy.decide(
            uow.session,
            checker=checker,
            approval_id=uuid.UUID(approval_id),
            accept=accept,
            now=now,
        )


async def _global(sessionmaker: Any) -> dict[str, int]:
    return await _counter(sessionmaker, budget.GLOBAL)


async def _reservation(sessionmaker: Any, rid: uuid.UUID) -> AIReservation:
    async with UnitOfWork(sessionmaker) as uow:
        return await uow.session.raw.get_one(AIReservation, rid)


async def _count(sessionmaker: Any, action: str) -> int:
    async with UnitOfWork(sessionmaker) as uow:
        return int(
            await uow.session.raw.scalar(
                select(func.count()).select_from(AuditLog).where(AuditLog.action == action)
            )
            or 0
        )


async def _setup_mandatory(
    sessionmaker: Any, committed_inr: int = 1990
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    # Admit first: the counter row for the period is created by the real admission path.
    rid = await _admit_unknown(sessionmaker, key=f"disc-{uuid.uuid4()}")
    await _seed_global_committed(sessionmaker, committed_inr * INR)
    await _report(sessionmaker, rid, 15 * INR, maker)
    return rid, maker, checker


async def test_mandatory_example_records_overrun_and_refuses_further_admission(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid, maker, checker = await _setup_mandatory(sessionmaker)
    approval = await _propose(sessionmaker, maker, rid)
    result = await _decide(sessionmaker, checker, approval)
    assert result["state"] == "executed" and result["outcome"] == "VERIFIED_ACTUAL_CHARGE"

    g = await _global(sessionmaker)
    assert g["committed"] == 2000 * INR  # capacity filled exactly
    assert g["overrun"] == 5 * INR  # explicit overrun
    assert g["reserved"] == 0 and g["unknown"] == 0
    # Actual economic expenditure: committed + overrun = 2,005 (prior 1,990 + actual 15).
    assert g["committed"] + g["overrun"] == 2005 * INR
    row = await _reservation(sessionmaker, rid)
    assert row.state == "committed"
    assert row.authoritative_micro_inr == 15 * INR  # full cost preserved, never clamped
    assert row.actual_micro_inr == 10 * INR  # within the reservation; CHECK keeps it bounded

    # Available capacity is zero: further expenditure-bearing admission is refused.
    with pytest.raises(AIUnavailableError) as info:
        await _reserve(sessionmaker, key=f"after-{uuid.uuid4()}", bound=TEN_INR_BOUND)
    assert info.value.details["reason"] in {"budget_exhausted", "open_discrepancy"}

    # Duplicate confirmation is economically inert.
    before = await _global(sessionmaker)
    again = await _decide(sessionmaker, checker, approval)
    assert again["replayed"] is True
    assert await _global(sessionmaker) == before


async def test_smaller_overrun_within_the_monthly_budget_is_committed_not_overrun(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid, maker, checker = await _setup_mandatory(sessionmaker, committed_inr=1000)
    approval = await _propose(sessionmaker, maker, rid)
    await _decide(sessionmaker, checker, approval)
    g = await _global(sessionmaker)
    assert g["committed"] == 1015 * INR  # 1,000 prior + 15 actual, all within capacity
    assert g["overrun"] == 0
    assert (await _reservation(sessionmaker, rid)).authoritative_micro_inr == 15 * INR
    # Capacity remains, so admission is still allowed.
    await _reserve(sessionmaker, key=f"room-{uuid.uuid4()}", bound=TEN_INR_BOUND)


async def test_pending_rejected_and_expired_proposals_change_no_balance(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid, maker, checker = await _setup_mandatory(sessionmaker)
    before = await _global(sessionmaker)

    pending = await _propose(sessionmaker, maker, rid)
    assert await _global(sessionmaker) == before
    assert (await _reservation(sessionmaker, rid)).state == "unknown"

    rejected = await _decide(sessionmaker, checker, pending, accept=False)
    assert rejected["state"] == "rejected"
    assert await _global(sessionmaker) == before
    assert (await _reservation(sessionmaker, rid)).state == "unknown"

    second = await _propose(sessionmaker, maker, rid)
    with pytest.raises(Conflict):
        await _decide(sessionmaker, checker, second, now=NOW + dt.timedelta(minutes=31))
    assert await _global(sessionmaker) == before
    assert (await _reservation(sessionmaker, rid)).state == "unknown"


async def test_maker_cannot_check_and_a_non_super_admin_cannot_propose(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid, maker, _checker = await _setup_mandatory(sessionmaker)
    approval = await _propose(sessionmaker, maker, rid)
    with pytest.raises(Forbidden):
        await _decide(sessionmaker, maker, approval)
    moderator = await _admin(sessionmaker, role="moderator")
    with pytest.raises(Forbidden):
        await _propose(sessionmaker, moderator, rid)


async def test_material_change_after_proposal_invalidates_execution(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid, maker, checker = await _setup_mandatory(sessionmaker)
    approval = await _propose(sessionmaker, maker, rid)
    await _seed_global_committed(sessionmaker, 1989 * INR)  # material accounting change
    before = await _global(sessionmaker)
    with pytest.raises(Conflict) as info:
        await _decide(sessionmaker, checker, approval)
    assert info.value.details["reason"] == "stale_proposal"
    assert await _global(sessionmaker) == before
    assert (await _reservation(sessionmaker, rid)).state == "unknown"


async def test_corrected_charge_is_append_only_and_keeps_the_reported_amount(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid, maker, checker = await _setup_mandatory(sessionmaker)
    approval = await _propose(
        sessionmaker, maker, rid, outcome="VERIFIED_CORRECTED_CHARGE", verified_micro_inr=12 * INR
    )
    await _decide(sessionmaker, checker, approval)
    g = await _global(sessionmaker)
    assert g["committed"] == 2000 * INR and g["overrun"] == 2 * INR
    assert g["committed"] + g["overrun"] == 2002 * INR  # 1,990 + corrected 12
    # The reported 15 remains in the immutable discrepancy row.
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.raw.execute(
                    select(AuditLog).where(
                        AuditLog.entity_id == rid,
                        AuditLog.action == reconciliation.DISCREPANCY_ACTION,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert all(r.after is not None for r in rows)
    assert [r.after["actual_micro_inr"] for r in rows if r.after is not None] == [15 * INR]


async def test_acknowledgement_is_not_economic_resolution(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid, maker, checker = await _setup_mandatory(sessionmaker)
    before = await _global(sessionmaker)
    ack = await _propose(
        sessionmaker,
        maker,
        rid,
        outcome="UNRESOLVED",
        evidence_kind=None,
        evidence_ref=None,
        verified_micro_inr=None,
    )
    await _decide(sessionmaker, checker, ack)
    assert await _global(sessionmaker) == before
    row = await _reservation(sessionmaker, rid)
    assert row.state == "unknown"  # exposure and the admission block stay in place
    with pytest.raises(AIUnavailableError) as info:
        await _reserve(sessionmaker, key=f"blocked-{uuid.uuid4()}", bound=TEN_INR_BOUND)
    assert info.value.details["reason"] == "open_discrepancy"


async def test_verified_not_billed_is_refused_against_a_recorded_billed_amount(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid, maker, _checker = await _setup_mandatory(sessionmaker)
    with pytest.raises(Conflict):
        await _propose(
            sessionmaker,
            maker,
            rid,
            outcome="VERIFIED_NOT_BILLED",
            evidence_kind="PROVEN_NOT_BILLED",
            verified_micro_inr=None,
        )


async def test_non_opaque_or_mismatched_evidence_is_refused(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid, maker, _checker = await _setup_mandatory(sessionmaker)
    with pytest.raises(ValidationFailed):
        await _propose(sessionmaker, maker, rid, evidence_ref="https://billing.example/x?sig=1")
    with pytest.raises(ValidationFailed):
        await _propose(sessionmaker, maker, rid, verified_micro_inr=14 * INR)  # not equal
    with pytest.raises(ValidationFailed):
        await _propose(sessionmaker, maker, rid, evidence_kind="PROVEN_NOT_BILLED")


async def test_resolution_releases_only_its_own_reservation(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """An unrelated UNKNOWN reservation is neither released nor committed by a resolution."""
    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    # Admit both reservations before any discrepancy exists: an open discrepancy blocks admission.
    unrelated = await _admit_unknown(sessionmaker, key=f"other-{uuid.uuid4()}")
    rid = await _admit_unknown(sessionmaker, key=f"disc-{uuid.uuid4()}", seed=False)
    await _seed_global_committed(sessionmaker, 1980 * INR)  # 1,980 + 10 + 10 stays within ₹2,000
    await _report(sessionmaker, rid, 15 * INR, maker)
    approval = await _propose(sessionmaker, maker, rid)
    await _decide(sessionmaker, checker, approval)
    assert (await _reservation(sessionmaker, unrelated)).state == "unknown"
    g = await _global(sessionmaker)
    assert g["unknown"] == 10 * INR  # only the unrelated reservation remains UNKNOWN
    assert g["reserved"] == 10 * INR


async def test_month_rollover_does_not_erase_an_unresolved_discrepancy(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _setup_mandatory(sessionmaker)
    next_month = NOW + dt.timedelta(days=5)  # 2027-01
    with pytest.raises(AIUnavailableError) as info:
        await _reserve(sessionmaker, key=f"jan-{uuid.uuid4()}", bound=TEN_INR_BOUND, now=next_month)
    assert info.value.details["reason"] == "open_discrepancy"


async def test_conservation_committed_plus_overrun_equals_prior_plus_authoritative(
    sessionmaker: Any, truncate_tables: None
) -> None:
    rid, maker, checker = await _setup_mandatory(sessionmaker)
    approval = await _propose(sessionmaker, maker, rid)
    await _decide(sessionmaker, checker, approval)
    g = await _global(sessionmaker)
    authoritative = (await _reservation(sessionmaker, rid)).authoritative_micro_inr
    assert authoritative is not None
    assert g["committed"] + g["overrun"] == 1990 * INR + authoritative
    assert g["committed"] <= g["limit"]


async def test_audit_persistence_failure_rolls_back_the_whole_resolution(
    sessionmaker: Any, truncate_tables: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the mandatory audit row cannot be written, no balance, reservation or approval changes."""
    rid, maker, checker = await _setup_mandatory(sessionmaker)
    approval = await _propose(sessionmaker, maker, rid)
    before = await _global(sessionmaker)

    def _refuse(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(discrepancy, "admin_audit", _refuse)
    with pytest.raises(RuntimeError):
        await _decide(sessionmaker, checker, approval)
    monkeypatch.undo()

    assert await _global(sessionmaker) == before
    assert (await _reservation(sessionmaker, rid)).state == "unknown"
    async with UnitOfWork(sessionmaker) as uow:
        state = await uow.session.raw.scalar(
            select(AdminActionApproval.state).where(AdminActionApproval.id == uuid.UUID(approval))
        )
    assert state == "pending"  # the approval is still executable later, exactly once
    # The same pending approval now executes exactly once.
    await _decide(sessionmaker, checker, approval)
    assert (await _reservation(sessionmaker, rid)).state == "committed"


async def test_verified_not_billed_releases_exposure_once_and_replay_is_inert(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Verified non-billing evidence releases only its own reservation, exactly once."""
    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    rid = await _admit_unknown(sessionmaker, key=f"nb-{uuid.uuid4()}")
    await _seed_global_committed(sessionmaker, 1900 * INR)
    approval = await _propose(
        sessionmaker,
        maker,
        rid,
        outcome="VERIFIED_NOT_BILLED",
        evidence_kind="PROVEN_NOT_BILLED",
        evidence_ref="no-charge-0002",
        verified_micro_inr=None,
    )
    await _decide(sessionmaker, checker, approval)
    g = await _global(sessionmaker)
    assert (await _reservation(sessionmaker, rid)).state == "released"
    assert g["committed"] == 1900 * INR and g["reserved"] == 0 and g["unknown"] == 0
    assert g["overrun"] == 0
    replay = await _decide(sessionmaker, checker, approval)
    assert replay["replayed"] is True
    assert await _global(sessionmaker) == g


async def _seed_feature_committed(sessionmaker: Any, feature: str, micro: int) -> None:
    """Fixture state: prior committed spend on one feature counter (no reservation behind it)."""
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.raw.execute(
            text(
                "UPDATE ai_budget_counters SET committed_micro_inr = :c "
                "WHERE period_key = '2026-12' AND scope = :s"
            ),
            {"c": micro, "s": feature},
        )


async def _counter_for(sessionmaker: Any, scope: str) -> dict[str, int]:
    return await _counter(sessionmaker, scope)


async def test_reservation_underestimate_within_all_scopes_is_not_an_overrun(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Item D: prior 1,900, reservation 10, verified 15. Economic expenditure is 1,915, the 5 INR
    is recorded as an underestimate of the reservation, capacity left is 85, and overrun is zero."""
    rid, maker, checker = await _setup_mandatory(sessionmaker, committed_inr=1900)
    approval = await _propose(sessionmaker, maker, rid)
    await _decide(sessionmaker, checker, approval)
    g = await _global(sessionmaker)
    assert g["committed"] == 1915 * INR
    assert g["overrun"] == 0
    assert g["committed"] + g["overrun"] == 1915 * INR
    assert g["limit"] - g["committed"] - g["reserved"] - g["overrun"] == 85 * INR
    row = await _reservation(sessionmaker, rid)
    assert (
        row.reserved_micro_inr == 10 * INR
    )  # the original reservation is preserved, not rewritten
    assert row.authoritative_micro_inr == 15 * INR


async def test_feature_budget_overrun_is_separate_from_the_global_budget(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """The job_parse feature budget (300) fills before the global budget (2,000). The 5 INR excess
    is a feature overrun; the global budget still has room, so its overrun stays zero."""
    rid = await _admit_unknown(sessionmaker, key=f"feat-{uuid.uuid4()}")
    await _seed_global_committed(sessionmaker, 1900 * INR)
    await _seed_feature_committed(sessionmaker, "job_parse", 290 * INR)
    await _report(sessionmaker, rid, 15 * INR, await _admin(sessionmaker))
    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    approval = await _propose(sessionmaker, maker, rid)
    await _decide(sessionmaker, checker, approval)
    feature = await _counter_for(sessionmaker, "job_parse")
    assert feature["committed"] == 300 * INR
    assert feature["overrun"] == 5 * INR
    assert feature["committed"] + feature["reserved"] <= feature["limit"]
    g = await _global(sessionmaker)
    assert g["committed"] == 1915 * INR
    assert g["overrun"] == 0
