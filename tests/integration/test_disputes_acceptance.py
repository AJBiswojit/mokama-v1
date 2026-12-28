"""Prompt 17 acceptance gate §§3-4,6: boundaries, arithmetic, RECORD_ONLY waiver.

Targeted evidence only — contracts already proven in test_disputes.py /
test_disputes_admin.py are cited, not duplicated (OD-4 SPLIT 50, exact-72h
complaint closure, mixed committed/uncommitted coexistence, decision replay).
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.disputes import Dispute, DisputeAllocation
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import EscrowTranche, ExternalPaymentRecord, PaymentOperation
from app.db.models.work import HourlySession, WorkDay
from app.modules.disputes import service as disputes
from app.modules.payments import service as pay_service
from app.modules.payments import settlement
from app.modules.payments.schemas import ExternalDeclarationCreate
from sqlalchemy import select

from tests.integration.test_disputes import (
    NOW,
    _admin,
    _confirm_all,
    _decide,
    _decide_body,
    _raise,
    daily_booking,
    hourly_booking,
)
from tests.integration.test_escrow_lifecycle import settings_for
from tests.integration.test_work_hourly_cancellation_policy import (
    _clock_out,
    _record_of,
    _trusted_arrival,
)
from tests.integration.test_work_hourly_execution import START, _cancel_job, _seed_hourly, _settings

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# §4 OD-4 mandatory matrix on captured=100000, protected earned=60000
# (SPLIT 50 -> 80000/20000 is proven by test_od4_example_split_on_contested_
# remainder_only; the remaining three points are executed here.)
# ---------------------------------------------------------------------------


async def _od4_booking(sessionmaker: Any, frozen_clock: Any) -> dict[str, Any]:
    return await daily_booking(
        sessionmaker,
        frozen_clock,
        wage=60_000,
        capture=100_000,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )


async def test_od4_favour_worker_pays_full_captured(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await _od4_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_WORKER", split_worker_pct=None),
    )
    assert result["eligible_adjudicable_paise"] == 40_000
    assert result["worker_allocation_paise"] == 100_000
    assert result["employer_allocation_paise"] == 0


async def test_od4_split_70_applies_only_to_the_remainder(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await _od4_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(split_worker_pct=70),
    )
    # 60000 floor untouched; 70% of the 40000 remainder = 28000.
    assert result["worker_allocation_paise"] == 88_000
    assert result["employer_allocation_paise"] == 12_000


async def test_od4_favour_employer_never_erases_established_wage(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await _od4_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["employer"], unit_id=ids["days"][0])
    result = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_EMPLOYER", split_worker_pct=None),
    )
    # Even a total employer win pays the established 60000 earned wage.
    assert result["worker_allocation_paise"] == 60_000
    assert result["employer_allocation_paise"] == 40_000


async def test_prior_partial_confirmation_preserves_adjudication_totals(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, tmp_path: Any, test_settings: Any
) -> None:
    """§4: 30000 confirmed before the dispute; SPLIT 50 still yields 80000 total."""
    ids = await _od4_booking(sessionmaker, frozen_clock)
    settings = settings_for(test_settings, tmp_path)
    async with UnitOfWork(sessionmaker) as uow:
        await settlement.reserve(
            uow.session,
            tranche_id=ids["tranches"][0],
            kind="RELEASE",
            amount_paise=30_000,
            occurrence="pre-dispute-partial-release",
            actor_id=ids["employer"],
            now=NOW,
        )
    await _confirm_all(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        prior = (
            await uow.session.execute(
                select(PaymentOperation).where(
                    PaymentOperation.tranche_id == ids["tranches"][0],
                    PaymentOperation.status == "CONFIRMED",
                )
            )
        ).scalar_one()
        assert prior.confirmed_amount_paise == 30_000
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), admin, _decide_body())
    # Secured 30000 counts toward the floor; new money = 50000, refund 20000.
    assert result["worker_allocation_paise"] == 50_000
    assert result["employer_allocation_paise"] == 20_000
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(DisputeAllocation).where(
                        DisputeAllocation.dispute_id == uuid.UUID(view["id"])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert rows[0].confirmed_worker_paise == 30_000
        assert rows[0].protected_paise == 30_000  # remaining floor, not double-counted
        assert rows[0].worker_new_paise == 50_000


async def test_hourly_multi_tranche_irregular_amounts_conserve_unit_rounding(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§4: eligible 101 over two tranches splits 51/50 exactly once.

    Floor 100 paise (60 payable minutes at 100 paise/hour), captured 201
    split [60, 141]; the single-tranche equivalent must agree paise-for-paise.
    """
    outcomes: list[tuple[int, int]] = []
    for captures in ([60, 141], [201]):
        ids = await hourly_booking(
            sessionmaker,
            frozen_clock,
            rate=100,
            payable_minutes=60,
            max_minutes=121,
            captures=list(captures),
        )
        admin = await _admin(sessionmaker)
        view = await _raise(
            sessionmaker,
            frozen_clock,
            actor=ids["worker"],
            unit_type="session",
            unit_id=ids["session"],
        )
        result = await _decide(
            sessionmaker, frozen_clock, uuid.UUID(view["id"]), admin, _decide_body()
        )
        outcomes.append(
            (int(result["worker_allocation_paise"]), int(result["employer_allocation_paise"]))
        )
        async with UnitOfWork(sessionmaker) as uow:
            rows = list(
                (
                    await uow.session.execute(
                        select(DisputeAllocation).where(
                            DisputeAllocation.dispute_id == uuid.UUID(view["id"])
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert sum(r.worker_new_paise for r in rows) == 151
            assert sum(r.employer_refund_paise for r in rows) == 50
            assert sum(r.captured_paise for r in rows) == 201
    assert outcomes == [(151, 50), (151, 50)]


# ---------------------------------------------------------------------------
# §3 complaint boundaries: committed/UNKNOWN ops, definitive failure,
# authoritative anchor independent of updated_at.
# ---------------------------------------------------------------------------


async def test_complaint_available_for_every_committed_op_status(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§3: REQUESTED/SUBMITTED/UNKNOWN/CONFIRMED never block a complaint.

    Every operation is aged 73h (beyond any provider-stuck window); the
    complaint registers immediately and freezes nothing.
    """
    for status in ("REQUESTED", "SUBMITTED", "UNKNOWN", "CONFIRMED"):
        ids = await daily_booking(sessionmaker, frozen_clock, capture=60_000)
        async with UnitOfWork(sessionmaker) as uow:
            await settlement.reserve(
                uow.session,
                tranche_id=ids["tranches"][0],
                kind="RELEASE",
                amount_paise=60_000,
                occurrence=f"aged-op-{status.lower()}",
                actor_id=ids["employer"],
                now=NOW - dt.timedelta(hours=73),
            )
            op = (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.tranche_id == ids["tranches"][0]
                    )
                )
            ).scalar_one()
            # Step through the 0005-legal lifecycle (REQUESTED -> SUBMITTED
            # -> UNKNOWN/CONFIRMED), aged 73h at creation.
            op.created_at = NOW - dt.timedelta(hours=73)
            if status != "REQUESTED":
                op.status = "SUBMITTED"
                await uow.session.flush()
            if status == "UNKNOWN":
                op.status = "UNKNOWN"
            elif status == "CONFIRMED":
                op.status = "CONFIRMED"
                op.confirmed_amount_paise = 60_000
                op.confirmed_at = NOW - dt.timedelta(hours=73)
        async with UnitOfWork(sessionmaker) as uow:
            tranche_before = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
            status_before = tranche_before.status
        view = await _raise(
            sessionmaker,
            frozen_clock,
            actor=ids["worker"],
            unit_id=ids["days"][0],
            kind="COMPLAINT",
        )
        assert view["kind"] == "COMPLAINT"
        async with UnitOfWork(sessionmaker) as uow:
            tranche = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
            assert tranche.status == status_before != "ON_HOLD_DISPUTE"
            day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
            assert day.status != "DISPUTED"
            op_after = await uow.session.raw.get_one(PaymentOperation, op.id)
            assert op_after.status == status  # unresolved op untouched


async def test_failed_operation_with_proven_no_effect_restores_financial_raise(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§3: a definitively failed operation holds no principal hostage."""
    ids = await daily_booking(sessionmaker, frozen_clock, capture=60_000)
    async with UnitOfWork(sessionmaker) as uow:
        await settlement.reserve(
            uow.session,
            tranche_id=ids["tranches"][0],
            kind="RELEASE",
            amount_paise=60_000,
            occurrence="failed-release",
            actor_id=ids["employer"],
            now=NOW,
        )
        op = (
            await uow.session.execute(
                select(PaymentOperation).where(PaymentOperation.tranche_id == ids["tranches"][0])
            )
        ).scalar_one()
        op.status = "FAILED"
        op.last_error = "provider definitively rejected: no economic effect"
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    assert view["kind"] == "FINANCIAL"
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
        assert tranche.status == "ON_HOLD_DISPUTE"  # full 60000 available again


async def test_complaint_window_ignores_unrelated_updated_at(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§3: the anchor is payment_settled_at only; updated_at cannot extend it."""
    ids = await daily_booking(
        sessionmaker, frozen_clock, day_status="PAID", payment_state="SETTLED"
    )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        day.payment_settled_at = NOW - dt.timedelta(hours=73)
        day.updated_at = NOW - dt.timedelta(minutes=1)  # recent unrelated touch
    with pytest.raises(Conflict) as exc:
        await _raise(
            sessionmaker,
            frozen_clock,
            actor=ids["worker"],
            unit_id=ids["days"][0],
            kind="COMPLAINT",
        )
    assert exc.value.details["reason"] == "complaint_window_closed"


# ---------------------------------------------------------------------------
# §6 RECORD_ONLY waiver identity at the gate's exact scale, through
# supported service paths only:
#   obligation 100000 (D-16-O max(earned 60000, guarantee 100000))
#   confirmed 30000 -> waived 40000 -> outstanding 30000 -> confirmed 60000.
# ---------------------------------------------------------------------------


async def _record_obligation_raw(
    sessionmaker: Any,
    unit_id: uuid.UUID,
    assignment_id: uuid.UUID,
    *,
    agreed: int,
    confirmed: int = 0,
    created_at: dt.datetime,
    state: str = "OUTSTANDING",
    unit_type: str = "session",
) -> uuid.UUID:
    record_id = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            ExternalPaymentRecord(
                id=record_id,
                assignment_id=assignment_id,
                work_day_id=unit_id if unit_type == "work_day" else None,
                session_id=unit_id if unit_type == "session" else None,
                agreed_due_paise=agreed,
                confirmed_total_paise=confirmed,
                balance_paise=agreed - confirmed,
                state=state,
                version=1,
                created_at=created_at,
            )
        )
    return record_id


async def test_record_only_guarantee_obligation_settles_through_supported_paths(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§6 supported path at gate scale: agreed 100000, confirmed 30000 first.

    The obligation here is max(earned 60000, D-16-O guarantee 100000). The
    guarantee is itself inside the protected floor (D-17-B), so a
    FAVOUR_EMPLOYER decision can waive nothing: eligible is exactly 0 and
    the full balance stays outstanding until confirmed. This demonstrates
    why the gate's abstract "waive 40000 of this shape" is unreachable: any
    supported RECORD_ONLY record is created at its own protected basis
    (earned, earned+adjustment, or the D-16-O guarantee), so the eligible
    remainder is structurally zero. The waiver identity with waived > 0 is
    proven in the companion test on the established obligation fixture.
    """
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY", rate=50_000
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=72))
    cancel_now = START + dt.timedelta(minutes=73)
    result = await _cancel_job(sessionmaker, job_id, employer, cancel_now)
    assert len(result["record_only_obligations"]) == 1
    record = await _record_of(sessionmaker, session_id)
    assert record.agreed_due_paise == 100_000  # max(earned 60000, 50% of 200000)
    assert record.balance_paise == 100_000 and record.confirmed_total_paise == 0
    # Align the DB-stamped creation anchor with the frozen-clock scenario
    # (the same backdating existing RECORD_ONLY fixtures apply).
    async with UnitOfWork(sessionmaker) as uow:
        stored = await uow.session.raw.get_one(ExternalPaymentRecord, record.id)
        stored.created_at = cancel_now

    # Pre-dispute partial receipt: employer declares, worker confirms.
    async with UnitOfWork(sessionmaker) as uow:
        declared = await pay_service.declare_external_payment(
            uow.session,
            actor_id=employer,
            unit_id=session_id,
            unit_type="session",
            body=ExternalDeclarationCreate(
                amount_paise=30_000, method="CASH", masked_reference="**cash"
            ),
            now=cancel_now + dt.timedelta(hours=1),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await pay_service.respond_external_payment(
            uow.session,
            actor_id=worker,
            declaration_id=uuid.UUID(str(declared["id"])),
            decision="confirm",
            now=cancel_now + dt.timedelta(hours=2),
            settings=_settings(),
        )
    record = await _record_of(sessionmaker, session_id)
    assert record.confirmed_total_paise == 30_000 and record.balance_paise == 70_000

    # Raise exactly at the 72h boundary; FAVOUR_EMPLOYER waives nothing
    # because the D-16-O guarantee obligation is fully protected.
    frozen_clock.set(cancel_now + dt.timedelta(hours=72))
    admin = await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=worker,
        unit_type="session",
        unit_id=session_id,
    )
    decided = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_EMPLOYER", split_worker_pct=None),
    )
    assert decided["eligible_adjudicable_paise"] == 0
    assert decided["worker_allocation_paise"] == 70_000
    assert decided["employer_allocation_paise"] == 0
    assert decided["outstanding_paise"] == 70_000
    record = await _record_of(sessionmaker, session_id)
    assert record.agreed_due_paise == 100_000
    assert record.confirmed_total_paise == 30_000
    assert record.waived_paise == 0
    assert record.balance_paise == 70_000
    async with UnitOfWork(sessionmaker) as uow:
        session_row = await uow.session.raw.get_one(HourlySession, session_id)
        assert (
            await uow.session.scalar(
                select(PaymentOperation.id).where(
                    PaymentOperation.assignment_id == session_row.assignment_id
                )
            )
            is None
        )  # no ESCROW artefact

    # B. Worker independently reports receipt of the remaining 70000; the
    # employer (authorized counterparty) confirms it.
    async with UnitOfWork(sessionmaker) as uow:
        declared = await pay_service.declare_external_payment(
            uow.session,
            actor_id=worker,
            unit_id=session_id,
            unit_type="session",
            body=ExternalDeclarationCreate(
                amount_paise=70_000, method="CASH", masked_reference="**cash"
            ),
            now=cancel_now + dt.timedelta(hours=80),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await pay_service.respond_external_payment(
            uow.session,
            actor_id=employer,
            declaration_id=uuid.UUID(str(declared["id"])),
            decision="confirm",
            now=cancel_now + dt.timedelta(hours=81),
            settings=_settings(),
        )
    record = await _record_of(sessionmaker, session_id)
    assert record.agreed_due_paise == 100_000
    assert record.confirmed_total_paise == 100_000
    assert record.waived_paise == 0
    assert record.balance_paise == 0
    assert record.state == "SETTLED"

    # E. Nothing remains adjudicable or declarable.
    frozen_clock.set(cancel_now + dt.timedelta(hours=90))
    with pytest.raises(Conflict):
        await _raise(
            sessionmaker,
            frozen_clock,
            actor=worker,
            unit_type="session",
            unit_id=session_id,
            category="non_payment",
        )
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await pay_service.declare_external_payment(
                uow.session,
                actor_id=employer,
                unit_id=session_id,
                unit_type="session",
                body=ExternalDeclarationCreate(
                    amount_paise=1, method="CASH", masked_reference="**cash"
                ),
                now=cancel_now + dt.timedelta(hours=91),
            )


async def test_record_only_waiver_identity_with_established_obligation(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§6 A/C/E at gate numbers on an established obligation fixture.

    agreed 100000 = confirmed 30000 + balance 70000; protected earned wage
    60000 (finished day) leaves an eligible margin of exactly 40000, which a
    FAVOUR_EMPLOYER decision waives: waived 40000, outstanding 30000. The
    identity itself is then replayed unchanged. (Provenance note: a record
    above the earned wage without an accepted adjustment is the established
    fixture pattern of test_disputes_admin; supported creators always set
    basis == protected basis — see the companion test. The fail-closed
    declaration refusal on this rigged state is asserted explicitly.)
    """
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        mode="RECORD_ONLY",
        wage=60_000,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )
    record_id = await _record_obligation_raw(
        sessionmaker,
        ids["days"][0],
        ids["assignment"],
        agreed=100_000,
        confirmed=30_000,
        created_at=NOW - dt.timedelta(days=4),
        state="PARTIALLY_PAID",
        unit_type="work_day",
    )
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    decided = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_EMPLOYER", split_worker_pct=None),
    )
    assert decided["eligible_adjudicable_paise"] == 40_000
    assert decided["worker_allocation_paise"] == 30_000  # outstanding, not receipt
    assert decided["employer_allocation_paise"] == 40_000
    assert decided["outstanding_paise"] == 30_000
    async with UnitOfWork(sessionmaker) as uow:
        record = await uow.session.raw.get_one(ExternalPaymentRecord, record_id)
        assert record.agreed_due_paise == 100_000
        assert record.confirmed_total_paise == 30_000
        assert record.waived_paise == 40_000
        assert record.balance_paise == 30_000
        assert record.state == "PARTIALLY_PAID"  # confirmed 30000 already received
        assert (
            await uow.session.scalar(
                select(PaymentOperation.id).where(
                    PaymentOperation.assignment_id == ids["assignment"]
                )
            )
            is None
        )

    # C. Replay: identical decision view, facts and allocations unchanged.
    replayed = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_EMPLOYER", split_worker_pct=None),
    )
    assert replayed["worker_allocation_paise"] == 30_000
    async with UnitOfWork(sessionmaker) as uow:
        record = await uow.session.raw.get_one(ExternalPaymentRecord, record_id)
        assert record.waived_paise == 40_000 and record.balance_paise == 30_000
        allocations = list(
            (
                await uow.session.execute(
                    select(DisputeAllocation).where(
                        DisputeAllocation.dispute_id == uuid.UUID(view["id"])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(allocations) == 1

    # The rigged agreed > wage+adjustment state is not a supported creation
    # state, so the declaration path fails closed (never invents a due) and
    # preserves every historical fact.
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await pay_service.declare_external_payment(
                uow.session,
                actor_id=ids["employer"],
                unit_id=ids["days"][0],
                unit_type="work_day",
                body=ExternalDeclarationCreate(
                    amount_paise=30_000, method="CASH", masked_reference="**cash"
                ),
                now=NOW + dt.timedelta(hours=1),
            )
    async with UnitOfWork(sessionmaker) as uow:
        record = await uow.session.raw.get_one(ExternalPaymentRecord, record_id)
        assert record.confirmed_total_paise == 30_000
        assert record.waived_paise == 40_000
        assert record.balance_paise == 30_000


async def test_record_only_eligibility_boundary_and_contested_bypass(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§6: 72h boundary is exact; an explicit contest never waits 72h."""
    # 72h minus one second: too early.
    ids = await daily_booking(
        sessionmaker, frozen_clock, mode="RECORD_ONLY", wage=60_000, day_status="SCHEDULED"
    )
    await _record_obligation_raw(
        sessionmaker,
        ids["days"][0],
        ids["assignment"],
        agreed=60_000,
        created_at=NOW - dt.timedelta(hours=72) + dt.timedelta(seconds=1),
        unit_type="work_day",
    )
    with pytest.raises(Conflict) as exc:
        await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    assert exc.value.details["reason"] == "dispute_too_early_record_only"

    # Exactly 72h: eligible. (Separate booking, same test DB.)
    ids = await daily_booking(
        sessionmaker, frozen_clock, mode="RECORD_ONLY", wage=60_000, day_status="SCHEDULED"
    )
    await _record_obligation_raw(
        sessionmaker,
        ids["days"][0],
        ids["assignment"],
        agreed=60_000,
        created_at=NOW - dt.timedelta(hours=72),
        unit_type="work_day",
    )
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    assert view["status"] == "OPEN"

    # Explicitly contested one hour after creation: no 72h wait.
    ids = await daily_booking(
        sessionmaker, frozen_clock, mode="RECORD_ONLY", wage=60_000, day_status="SCHEDULED"
    )
    await _record_obligation_raw(
        sessionmaker,
        ids["days"][0],
        ids["assignment"],
        agreed=60_000,
        created_at=NOW - dt.timedelta(hours=1),
        state="CONTESTED",
        unit_type="work_day",
    )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        day.payment_state = "CONTESTED"
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    assert view["status"] == "OPEN"


# ---------------------------------------------------------------------------
# §5 ESCROW settlement conservation: prior refunds, failed/UNKNOWN legs,
# entitlement above captured principal.
# ---------------------------------------------------------------------------


async def test_prior_partial_refund_reduces_available_without_double_counting(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, tmp_path: Any, test_settings: Any
) -> None:
    ids = await _od4_booking(sessionmaker, frozen_clock)
    settings = settings_for(test_settings, tmp_path)
    async with UnitOfWork(sessionmaker) as uow:
        await settlement.reserve(
            uow.session,
            tranche_id=ids["tranches"][0],
            kind="REFUND",
            amount_paise=10_000,
            occurrence="pre-dispute-partial-refund",
            actor_id=ids["employer"],
            now=NOW,
        )
    await _confirm_all(sessionmaker, settings, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), admin, _decide_body())
    # Captured 100000 - prior refund 10000 = 90000 available; floor 60000,
    # eligible 30000; SPLIT 50 -> worker new 75000, employer new 15000.
    assert result["worker_allocation_paise"] == 75_000
    assert result["employer_allocation_paise"] == 15_000
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(DisputeAllocation).where(
                        DisputeAllocation.dispute_id == uuid.UUID(view["id"])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert rows[0].captured_paise == 100_000
        assert rows[0].confirmed_employer_paise == 10_000
        assert rows[0].available_paise == 90_000
        # Conservation: 10000 prior + 75000 + 15000 = 100000 captured.
        assert (
            rows[0].confirmed_employer_paise
            + rows[0].worker_new_paise
            + rows[0].employer_refund_paise
            == 100_000
        )


async def _sync_dispute(sessionmaker: Any, operation_id: uuid.UUID) -> None:
    """Run the production settlement sync for one operation's dispute."""
    from app.db.models.payments import ProviderCall
    from app.modules.payments.settlement import _sync_dispute_settlement

    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        call = (
            await uow.session.execute(
                select(ProviderCall).where(ProviderCall.idempotency_ref == operation.operation_key)
            )
        ).scalar_one()
        await _sync_dispute_settlement(uow.session, call, operation)


async def test_failed_and_unknown_legs_never_report_settled(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, tmp_path: Any, test_settings: Any
) -> None:
    from tests.integration.test_disputes import _dispute_row
    from tests.integration.test_escrow_lifecycle import event, publish

    ids = await _od4_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    settings = settings_for(test_settings, tmp_path)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), admin, _decide_body())
    dispute_id = uuid.UUID(view["id"])
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        ops = list(
            (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.tranche_id == ids["tranches"][0],
                        PaymentOperation.status == "SUBMITTED",
                    )
                )
            )
            .scalars()
            .all()
        )
        release_op = next(o for o in ops if o.kind == "RELEASE")
        refund_op = next(o for o in ops if o.kind == "REFUND")
        assert (release_op.requested_amount_paise, refund_op.requested_amount_paise) == (
            80_000,
            20_000,
        )
    # Confirm only the RELEASE leg through the real provider-event path.
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.settled",
        operation_key=release_op.operation_key,
        provider_reference=release_op.provider_reference,
        amount_paise=80_000,
    )
    await publish(sessionmaker, settings, frozen_clock)
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.settlement_status == "PARTIALLY_SETTLED"

    # UNKNOWN: still reserved, still not settled.
    async with UnitOfWork(sessionmaker) as uow:
        op = await uow.session.raw.get_one(PaymentOperation, refund_op.id)
        op.status = "UNKNOWN"
    await _sync_dispute(sessionmaker, refund_op.id)
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.settlement_status == "PARTIALLY_SETTLED"
    async with UnitOfWork(sessionmaker) as uow:
        snapshot = await disputes.compute_snapshot(
            uow.session,
            await uow.session.raw.get_one(BookingAssignment, ids["assignment"]),
            await uow.session.raw.get_one(WorkDay, ids["days"][0]),
            "work_day",
            _settings(),
        )
        assert snapshot.available_total == 0  # UNKNOWN leg remains reserved

    # Definitive failure of the refund leg: never SETTLED, still retrievable.
    async with UnitOfWork(sessionmaker) as uow:
        op = await uow.session.raw.get_one(PaymentOperation, refund_op.id)
        op.status = "FAILED"
        op.last_error = "provider definitively rejected: no economic effect"
    await _sync_dispute(sessionmaker, refund_op.id)
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.settlement_status == "PARTIALLY_SETTLED"  # never silently SETTLED
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.payment_state != "SETTLED"
        assert day.payment_settled_at is None
        detail = await disputes.admin_detail(uow.session, dispute_id, actor_role="moderator")
    failed = [o for o in detail["payment_operations"] if o["kind"] == "REFUND"]
    assert failed and failed[0]["requested_amount_paise"] == 20_000
    assert failed[0]["status"] == "FAILED"


async def test_all_legs_failed_reports_outstanding_not_settled(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, tmp_path: Any, test_settings: Any
) -> None:
    from tests.integration.test_disputes import _dispute_row
    from tests.integration.test_escrow_lifecycle import publish

    ids = await _od4_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    settings = settings_for(test_settings, tmp_path)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), admin, _decide_body())
    dispute_id = uuid.UUID(view["id"])
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        ops = list(
            (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.tranche_id == ids["tranches"][0],
                        PaymentOperation.status == "SUBMITTED",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(ops) == 2
        for op in ops:
            op.status = "FAILED"
            op.last_error = "provider definitively rejected: no economic effect"
    await _sync_dispute(sessionmaker, ops[0].id)
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.settlement_status == "OUTSTANDING"
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.payment_state != "SETTLED"


async def test_entitlement_above_captured_records_retrievable_shortfall(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§§4-5: entitlement 100000 over captured 60000 leaves a 40000 shortfall."""
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        wage=100_000,
        capture=60_000,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_WORKER", split_worker_pct=None),
    )
    assert result["worker_allocation_paise"] == 60_000  # only captured principal
    assert result["outstanding_paise"] == 40_000  # shortfall, never invented money
    async with UnitOfWork(sessionmaker) as uow:
        dispute = await uow.session.raw.get_one(Dispute, uuid.UUID(view["id"]))
        assert dispute.outstanding_paise == 40_000
        detail = await disputes.admin_detail(uow.session, dispute.id, actor_role="moderator")
        assert detail["outstanding_paise"] == 40_000
        ops = list(
            (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.tranche_id == ids["tranches"][0]
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [(o.kind, o.requested_amount_paise) for o in ops] == [("RELEASE", 60_000)]
