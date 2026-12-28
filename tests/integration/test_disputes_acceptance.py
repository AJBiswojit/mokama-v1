"""Prompt 17 acceptance gate §§3-4,6: boundaries, arithmetic, RECORD_ONLY waiver.

Targeted evidence only — contracts already proven in test_disputes.py /
test_disputes_admin.py are cited, not duplicated (OD-4 SPLIT 50, exact-72h
complaint closure, mixed committed/uncommitted coexistence, decision replay).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict, Forbidden, ValidationFailed
from app.core.errors import InvalidStateTransition as _InvalidStateTransition
from app.core.uow import UnitOfWork
from app.db.models.disputes import Dispute, DisputeAllocation, DisputeEvidence
from app.db.models.identity import AdminActionApproval, AdminUser, AuthSession, File, User
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import EscrowTranche, ExternalPaymentRecord, PaymentOperation
from app.db.models.trust_ops import (
    AuditLog,
    HonourEvent,
    Notification,
    OutboxEvent,
    ScheduledAction,
)
from app.db.models.work import HourlySession, HourlySessionEvent, WorkDay, WorkDayEvent
from app.main import create_app
from app.modules.admin_auth.credentials import HashSlots
from app.modules.admin_auth.service import AdminAuth
from app.modules.disputes import service as disputes
from app.modules.disputes.handlers import dispute_overdue_digest
from app.modules.notifications.catalogue import render_template
from app.modules.payments import service as pay_service
from app.modules.payments import settlement
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.reference.seed import run_seed
from app.modules.scheduler import service as scheduler_service
from app.modules.scheduler.handlers import production_registry
from app.modules.scheduler.recurrence import BUSINESS_TZ, occurrence_entity_id
from app.workers.outbox_publisher import OutboxPublisher
from app.workers.scheduler_loop import SchedulerEngine
from sqlalchemy import select, text

from tests.integration.jobs_support import app_settings, client_for
from tests.integration.jobs_support import headers as auth_headers
from tests.integration.requests_support import make_employer, make_worker, reference_data
from tests.integration.test_disputes import (
    NOW,
    _admin,
    _confirm_all,
    _decide,
    _decide_body,
    _dispute_row,
    _file_row,
    _funded_tranche,
    _raise,
    _scores,
    daily_booking,
    hourly_booking,
)
from tests.integration.test_disputes_admin import _audit_rows, _record_obligation, _run_handler
from tests.integration.test_escrow_lifecycle import settings_for
from tests.integration.test_honour_engine import add_assignment, add_workday
from tests.integration.test_scheduler_runtime_permissions import _FakeRedis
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


# ---------------------------------------------------------------------------
# §8 maker-checker thresholds, cumulative exposure, checker lifecycle,
# stale-fact execution guards, disabled/support admin refusals.
# ---------------------------------------------------------------------------


async def _large_booking(sessionmaker: Any, frozen_clock: Any, capture: int) -> dict[str, Any]:
    return await daily_booking(
        sessionmaker,
        frozen_clock,
        wage=60_000,
        capture=capture,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )


async def test_threshold_minus_one_paise_executes_without_checker(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await _large_booking(sessionmaker, frozen_clock, capture=499_999)
    moderator = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(
        sessionmaker, frozen_clock, uuid.UUID(view["id"]), moderator, _decide_body()
    )
    assert result["state"] == "executed"
    # eligible 439999 at 50%: HALF_UP worker share 220000, employer 219999.
    assert result["worker_allocation_paise"] == 280_000
    assert result["employer_allocation_paise"] == 219_999


async def test_threshold_exact_and_plus_one_require_checker(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    for capture in (500_000, 500_001):
        ids = await _large_booking(sessionmaker, frozen_clock, capture=capture)
        moderator = await _admin(sessionmaker)
        maker = await _admin(sessionmaker, role="super_admin")
        view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
        with pytest.raises(Forbidden) as exc:
            await _decide(
                sessionmaker, frozen_clock, uuid.UUID(view["id"]), moderator, _decide_body()
            )
        assert exc.value.details["reason"] == "threshold_requires_super_admin"
        proposed = await _decide(
            sessionmaker, frozen_clock, uuid.UUID(view["id"]), maker, _decide_body()
        )
        assert proposed["state"] == "pending_checker"
        assert proposed["exposure_paise"] == capture


async def test_cumulative_exposure_blocks_sequential_splitting(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        wage=60_000,
        capture=300_000,
        day_status="WORK_FINISHED",
        payment_state="DUE",
        days=2,
    )
    moderator = await _admin(sessionmaker)
    maker = await _admin(sessionmaker, role="super_admin")
    first = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    executed = await _decide(
        sessionmaker, frozen_clock, uuid.UUID(first["id"]), moderator, _decide_body()
    )
    assert executed["state"] == "executed"  # 300000 alone is below threshold
    second = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][1])
    # 300000 (executed) + 300000 (this) crosses 500000 cumulatively.
    with pytest.raises(Forbidden) as exc:
        await _decide(
            sessionmaker, frozen_clock, uuid.UUID(second["id"]), moderator, _decide_body()
        )
    assert exc.value.details["reason"] == "threshold_requires_super_admin"
    proposed = await _decide(
        sessionmaker, frozen_clock, uuid.UUID(second["id"]), maker, _decide_body()
    )
    assert proposed["state"] == "pending_checker"
    assert proposed["exposure_paise"] == 300_000


async def test_checker_rejection_changes_nothing_and_case_continues(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await _large_booking(sessionmaker, frozen_clock, capture=660_000)
    maker = await _admin(sessionmaker, role="super_admin")
    checker = await _admin(sessionmaker, role="super_admin")
    checker2 = await _admin(sessionmaker, role="super_admin")
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    proposed = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    approval_id = uuid.UUID(proposed["approval_id"])
    async with UnitOfWork(sessionmaker) as uow:
        rejected = await disputes.check_decision(
            uow.session,
            dispute_id,
            approval_id,
            actor_id=checker,
            accept=False,
            now=frozen_clock.now(),
        )
    assert rejected["state"] == "rejected"
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.decision is None and dispute.status == "OPEN"
    async with UnitOfWork(sessionmaker) as uow:
        assert (
            await uow.session.scalar(
                select(PaymentOperation.id).where(PaymentOperation.tranche_id == ids["tranches"][0])
            )
            is None
        )  # rejection reserved nothing
    # The case continues: a fresh proposal can be checked and executed once.
    proposed2 = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    assert proposed2["state"] == "pending_checker"
    approval2 = uuid.UUID(proposed2["approval_id"])
    assert approval2 != approval_id
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.check_decision(
            uow.session,
            dispute_id,
            approval2,
            actor_id=checker2,
            accept=True,
            now=frozen_clock.now(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        executed = await disputes.execute_decision(
            uow.session,
            dispute_id,
            approval2,
            actor_id=checker2,
            now=frozen_clock.now(),
            settings=_settings(),
        )
    assert executed["worker_allocation_paise"] == 360_000
    async with UnitOfWork(sessionmaker) as uow:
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
        assert sorted((o.kind, o.requested_amount_paise) for o in ops) == [
            ("REFUND", 300_000),
            ("RELEASE", 360_000),
        ]


async def test_checker_approval_expires_at_thirty_minutes(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await _large_booking(sessionmaker, frozen_clock, capture=660_000)
    maker = await _admin(sessionmaker, role="super_admin")
    checker = await _admin(sessionmaker, role="super_admin")
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    proposed = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    approval_id = uuid.UUID(proposed["approval_id"])
    frozen_clock.set(NOW + dt.timedelta(minutes=30))
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict):
            await disputes.check_decision(
                uow.session,
                dispute_id,
                approval_id,
                actor_id=checker,
                accept=True,
                now=frozen_clock.now(),
            )
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.decision is None  # expiry released nothing, decided nothing


async def _check_and_execute(
    sessionmaker: Any, frozen_clock: Any, dispute_id: Any, approval_id: Any, checker: uuid.UUID
) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.check_decision(
            uow.session,
            dispute_id,
            approval_id,
            actor_id=checker,
            accept=True,
            now=frozen_clock.now(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        executed: dict[str, Any] = await disputes.execute_decision(
            uow.session,
            dispute_id,
            approval_id,
            actor_id=checker,
            now=frozen_clock.now(),
            settings=_settings(),
        )
    return executed


async def test_evidence_change_after_proposal_blocks_execution(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await _large_booking(sessionmaker, frozen_clock, capture=660_000)
    maker = await _admin(sessionmaker, role="super_admin")
    checker = await _admin(sessionmaker, role="super_admin")
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    proposed = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    approval_id = uuid.UUID(proposed["approval_id"])
    # Material evidence arrives after proposal, before check/execute.
    file_row = File(
        id=uuid.uuid4(),
        owner_user_id=ids["worker"],
        purpose="dispute_evidence",
        storage_key="final/dispute-evidence-new",
        content_type="image/png",
        size_bytes=10,
        sha256="c" * 64,
        scanned_status="clean",
        scan_sha256="c" * 64,
        is_private=True,
    )
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(file_row)
        await uow.session.flush()
        await disputes.attach_evidence(
            uow.session,
            dispute_id,
            actor_id=ids["worker"],
            file_id=file_row.id,
            note="new attendance photo",
            now=frozen_clock.now(),
            production=False,
        )
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.check_decision(
            uow.session,
            dispute_id,
            approval_id,
            actor_id=checker,
            accept=True,
            now=frozen_clock.now(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as exc:
            await disputes.execute_decision(
                uow.session,
                dispute_id,
                approval_id,
                actor_id=checker,
                now=frozen_clock.now(),
                settings=_settings(),
            )
    assert exc.value.details["reason"] == "decision_facts_changed"
    async with UnitOfWork(sessionmaker) as uow:
        assert (
            await uow.session.scalar(
                select(PaymentOperation.id).where(PaymentOperation.tranche_id == ids["tranches"][0])
            )
            is None
        )
    # Re-proposal binds the new inventory and executes exactly once.
    reproposed = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    assert reproposed["state"] == "pending_checker"
    executed = await _check_and_execute(
        sessionmaker, frozen_clock, dispute_id, uuid.UUID(reproposed["approval_id"]), checker
    )
    assert executed["worker_allocation_paise"] == 360_000


async def test_financial_change_after_proposal_blocks_execution(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§8: an external confirmation between check and execute stales the deal.

    RECORD_ONLY obligation 1000000 (D-16-O guarantee over a 2000000 base at
    rate 500000/h) crosses the threshold alone. After proposal and checker
    approval, a 100000 external confirmation lands through the supported
    declaration path; execution recomputes different facts and refuses.
    """
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY", rate=500_000
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=72))
    cancel_now = START + dt.timedelta(minutes=73)
    await _cancel_job(sessionmaker, job_id, employer, cancel_now)
    record = await _record_of(sessionmaker, session_id)
    assert record.agreed_due_paise == 1_000_000
    async with UnitOfWork(sessionmaker) as uow:
        stored = await uow.session.raw.get_one(ExternalPaymentRecord, record.id)
        stored.created_at = cancel_now

    frozen_clock.set(cancel_now + dt.timedelta(hours=72))
    maker = await _admin(sessionmaker, role="super_admin")
    checker = await _admin(sessionmaker, role="super_admin")
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=worker,
        unit_type="session",
        unit_id=session_id,
    )
    dispute_id = uuid.UUID(view["id"])
    proposed = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    assert proposed["state"] == "pending_checker"
    assert proposed["exposure_paise"] == 1_000_000
    approval_id = uuid.UUID(proposed["approval_id"])
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.check_decision(
            uow.session,
            dispute_id,
            approval_id,
            actor_id=checker,
            accept=True,
            now=frozen_clock.now(),
        )

    # Material financial change after approval: 100000 confirmed externally.
    async with UnitOfWork(sessionmaker) as uow:
        declared = await pay_service.declare_external_payment(
            uow.session,
            actor_id=employer,
            unit_id=session_id,
            unit_type="session",
            body=ExternalDeclarationCreate(
                amount_paise=100_000, method="CASH", masked_reference="**cash"
            ),
            now=cancel_now + dt.timedelta(hours=80),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await pay_service.respond_external_payment(
            uow.session,
            actor_id=worker,
            declaration_id=uuid.UUID(str(declared["id"])),
            decision="confirm",
            now=cancel_now + dt.timedelta(hours=81),
            settings=_settings(),
        )
    record = await _record_of(sessionmaker, session_id)
    assert record.confirmed_total_paise == 100_000 and record.balance_paise == 900_000

    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as exc:
            await disputes.execute_decision(
                uow.session,
                dispute_id,
                approval_id,
                actor_id=checker,
                now=frozen_clock.now(),
                settings=_settings(),
            )
    assert exc.value.details["reason"] == "decision_facts_changed"
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.decision is None
    record = await _record_of(sessionmaker, session_id)
    assert record.balance_paise == 900_000 and record.waived_paise == 0

    # Re-proposal on the new facts executes the corrected amounts once.
    reproposed = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    executed = await _check_and_execute(
        sessionmaker, frozen_clock, dispute_id, uuid.UUID(reproposed["approval_id"]), checker
    )
    assert executed["worker_allocation_paise"] == 900_000
    assert executed["employer_allocation_paise"] == 0


async def _set_admin_status(sessionmaker: Any, admin_id: uuid.UUID, status: str) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        admin = await uow.session.raw.get_one(AdminUser, admin_id)
        admin.status = status


async def test_disabled_and_support_admins_cannot_decide_or_check(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await _large_booking(sessionmaker, frozen_clock, capture=660_000)
    support = await _admin(sessionmaker, role="support")
    disabled_maker = await _admin(sessionmaker, role="super_admin")
    maker = await _admin(sessionmaker, role="super_admin")
    checker = await _admin(sessionmaker, role="super_admin")
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])

    # Support holds read-only access: no DISPUTES permission to decide.
    with pytest.raises(Forbidden):
        await _decide(sessionmaker, frozen_clock, dispute_id, support, _decide_body())
    # Disabled administrator: current_approver refuses before any mutation.
    await _set_admin_status(sessionmaker, disabled_maker, "disabled")
    with pytest.raises(Forbidden):
        await _decide(sessionmaker, frozen_clock, dispute_id, disabled_maker, _decide_body())

    proposed = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    approval_id = uuid.UUID(proposed["approval_id"])
    # Checker disabled between proposal and check.
    await _set_admin_status(sessionmaker, checker, "disabled")
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Forbidden):
            await disputes.check_decision(
                uow.session,
                dispute_id,
                approval_id,
                actor_id=checker,
                accept=True,
                now=frozen_clock.now(),
            )
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.decision is None


# ---------------------------------------------------------------------------
# §7 dispute concurrency: barrier-released independent transactions.
# ---------------------------------------------------------------------------


async def _race(*coroutines: Any) -> list[Any]:
    """Release all coroutines simultaneously from one barrier."""
    barrier = asyncio.Barrier(len(coroutines))

    async def wrap(coroutine: Any) -> Any:
        await barrier.wait()
        return await coroutine

    return list(await asyncio.gather(*(wrap(c) for c in coroutines), return_exceptions=True))


async def test_race_raise_vs_release_reservation_exactly_one_wins(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock, capture=60_000)

    async def reserve_release() -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            return await settlement.reserve(
                uow.session,
                tranche_id=ids["tranches"][0],
                kind="RELEASE",
                amount_paise=60_000,
                occurrence="race-release",
                actor_id=ids["employer"],
                now=NOW,
            )

    results = await _race(
        _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0]),
        reserve_release(),
    )
    wins = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, Conflict)]
    assert len(wins) + len(conflicts) == 2
    assert len(wins) == 1 and len(conflicts) == 1
    disputes_won = wins if isinstance(wins[0], dict) else []
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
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
        dispute_rows = list((await uow.session.execute(select(Dispute))).scalars().all())
        if disputes_won:
            # Raise won: frozen, and the reservation was refused.
            assert len(dispute_rows) == 1
            assert tranche.status == "ON_HOLD_DISPUTE"
            assert ops == []
            assert isinstance(conflicts[0], Conflict)
            assert conflicts[0].details["reason"] == "financial_dispute_freeze"
        else:
            # Reservation won: fully committed, raise refused to complaint.
            assert dispute_rows == []
            assert [(o.kind, o.requested_amount_paise) for o in ops] == [("RELEASE", 60_000)]
            assert conflicts[0].details["reason"] == "financial_fully_committed_use_complaint"


async def test_race_raise_vs_employer_cancellation_single_outcome(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    from app.modules.payments.cancellation import cancel_with_settlement

    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    cancel_now = START - dt.timedelta(hours=1)

    async def cancel() -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            return await cancel_with_settlement(
                uow.session,
                job_id=job_id,
                actor=employer,
                worker_cancel=False,
                reason="Employer cancelled the hourly shift",
                now=cancel_now,
                settings=_settings(),
            )

    results = await _race(
        _raise(
            sessionmaker,
            frozen_clock,
            actor=_worker,
            unit_type="session",
            unit_id=session_id,
        ),
        cancel(),
    )
    async with UnitOfWork(sessionmaker) as uow:
        dispute_rows = list((await uow.session.execute(select(Dispute))).scalars().all())
        ops = list(
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.assignment_id.is_not(None))
                )
            )
            .scalars()
            .all()
        )
        refund_ops = [o for o in ops if o.kind == "REFUND"]
        session_row = await uow.session.raw.get_one(HourlySession, session_id)
    # Exactly one authoritative outcome: a freeze OR a cancellation refund.
    assert (len(dispute_rows) == 1) != (len(refund_ops) == 1)
    if dispute_rows:
        assert session_row.status == "DISPUTED"
        assert isinstance(results[1], Exception) or results[1] is not None
    else:
        assert session_row.status == "CANCELLED"
        # Late-cancel split of the 40000 base: 25% worker compensation
        # release (10000) + 30000 refund; exactly one refund operation row.
        assert refund_ops[0].requested_amount_paise == 30_000
        release_ops = [o for o in ops if o.kind == "RELEASE"]
        assert sum(o.requested_amount_paise for o in release_ops) == 10_000


async def test_race_two_admins_deciding_one_decision_wins(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        capture=100_000,
        wage=60_000,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )
    admin_a = await _admin(sessionmaker)
    admin_b = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    results = await _race(
        _decide(sessionmaker, frozen_clock, dispute_id, admin_a, _decide_body()),
        _decide(
            sessionmaker,
            frozen_clock,
            dispute_id,
            admin_b,
            _decide_body(decision="FAVOUR_WORKER", split_worker_pct=None),
        ),
    )
    successes = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, Conflict)]
    assert len(successes) == 1 and len(conflicts) == 1
    assert conflicts[0].details["reason"] == "dispute_decision_conflict"
    dispute = await _dispute_row(sessionmaker, dispute_id)
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(DisputeAllocation).where(DisputeAllocation.dispute_id == dispute_id)
                )
            )
            .scalars()
            .all()
        )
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
    assert len(rows) == 1
    assert sum(o.requested_amount_paise for o in ops) == (
        (dispute.worker_allocation_paise or 0) + (dispute.employer_allocation_paise or 0)
    )


async def test_race_concurrent_below_threshold_decisions_hit_cumulative_gate(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        wage=60_000,
        capture=300_000,
        day_status="WORK_FINISHED",
        payment_state="DUE",
        days=2,
    )
    moderator_a = await _admin(sessionmaker)
    moderator_b = await _admin(sessionmaker)
    first = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    second = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][1])
    results = await _race(
        _decide(sessionmaker, frozen_clock, uuid.UUID(first["id"]), moderator_a, _decide_body()),
        _decide(sessionmaker, frozen_clock, uuid.UUID(second["id"]), moderator_b, _decide_body()),
    )
    successes = [r for r in results if isinstance(r, dict)]
    refusals = [r for r in results if isinstance(r, Forbidden)]
    # Serialize-by-lock: one executes at 300000, the other sees cumulative
    # 300000 + 300000 >= threshold and is refused to the checker path.
    assert len(successes) == 1 and len(refusals) == 1
    assert refusals[0].details["reason"] == "threshold_requires_super_admin"


async def test_race_raise_vs_provider_confirmation_preserves_both_facts(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, tmp_path: Any, test_settings: Any
) -> None:
    from tests.integration.test_escrow_lifecycle import event, publish

    ids = await daily_booking(sessionmaker, frozen_clock, capture=60_000)
    settings = settings_for(test_settings, tmp_path)
    async with UnitOfWork(sessionmaker) as uow:
        await settlement.reserve(
            uow.session,
            tranche_id=ids["tranches"][0],
            kind="RELEASE",
            amount_paise=30_000,
            occurrence="race-inflight-release",
            actor_id=ids["employer"],
            now=NOW,
        )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        op = (
            await uow.session.execute(
                select(PaymentOperation).where(
                    PaymentOperation.tranche_id == ids["tranches"][0],
                    PaymentOperation.status == "SUBMITTED",
                )
            )
        ).scalar_one()
        op_key, op_ref = op.operation_key, op.provider_reference

    async def confirm() -> Any:
        await event(
            sessionmaker,
            settings,
            frozen_clock,
            kind="release.settled",
            operation_key=op_key,
            provider_reference=op_ref,
            amount_paise=30_000,
        )
        return await publish(sessionmaker, settings, frozen_clock)

    results = await _race(
        _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0]),
        confirm(),
    )
    assert not any(isinstance(r, Exception) for r in results), results
    async with UnitOfWork(sessionmaker) as uow:
        settled = await uow.session.raw.get_one(PaymentOperation, op.id)
        assert settled.status == "CONFIRMED"  # committed money never reversed
        assert settled.confirmed_amount_paise == 30_000
        tranche = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
        assert tranche.status == "ON_HOLD_DISPUTE"  # remainder frozen either order
        dispute_rows = list((await uow.session.execute(select(Dispute))).scalars().all())
        assert len(dispute_rows) == 1


async def test_race_raise_vs_external_confirmation_exactly_once(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=60))
    cancel_now = START + dt.timedelta(minutes=61)
    await _cancel_job(sessionmaker, job_id, employer, cancel_now)
    record = await _record_of(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        stored = await uow.session.raw.get_one(ExternalPaymentRecord, record.id)
        stored.created_at = cancel_now
    declare_now = cancel_now + dt.timedelta(hours=71)
    async with UnitOfWork(sessionmaker) as uow:
        declared = await pay_service.declare_external_payment(
            uow.session,
            actor_id=employer,
            unit_id=session_id,
            unit_type="session",
            body=ExternalDeclarationCreate(
                amount_paise=5_000, method="CASH", masked_reference="**cash"
            ),
            now=declare_now,
        )
    declaration_id = uuid.UUID(str(declared["id"]))
    frozen_clock.set(cancel_now + dt.timedelta(hours=72))

    async def respond() -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            return await pay_service.respond_external_payment(
                uow.session,
                actor_id=worker,
                declaration_id=declaration_id,
                decision="confirm",
                now=frozen_clock.now(),
                settings=_settings(),
            )

    results = await _race(
        _raise(
            sessionmaker,
            frozen_clock,
            actor=worker,
            unit_type="session",
            unit_id=session_id,
        ),
        respond(),
    )
    assert not any(isinstance(r, Exception) for r in results), results
    record = await _record_of(sessionmaker, session_id)
    assert record.confirmed_total_paise == 5_000  # exactly once, either order
    assert record.balance_paise == 15_000
    async with UnitOfWork(sessionmaker) as uow:
        dispute_rows = list((await uow.session.execute(select(Dispute))).scalars().all())
        assert len(dispute_rows) == 1
        assert (
            await uow.session.scalar(
                select(PaymentOperation.id).where(
                    PaymentOperation.assignment_id == dispute_rows[0].assignment_id
                )
            )
            is None
        )


async def test_race_raise_vs_manual_approval_no_double_commitment(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    from app.modules.work import hourly_lifecycle

    ids = await hourly_booking(
        sessionmaker,
        frozen_clock,
        rate=60_000,
        payable_minutes=60,
        captures=[80_000],
    )
    frozen_clock.set(NOW)

    async def approve() -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            return await hourly_lifecycle.approve(
                uow.session,
                session_id=ids["session"],
                actor_id=ids["employer"],
                actor_type="employer",
                now=NOW,
                settings=_settings(),
            )

    results = await _race(
        _raise(
            sessionmaker,
            frozen_clock,
            actor=ids["worker"],
            unit_type="session",
            unit_id=ids["session"],
        ),
        approve(),
    )
    allowed = (Conflict, _InvalidStateTransition, Forbidden)
    assert all(not isinstance(r, Exception) or isinstance(r, allowed) for r in results), results
    async with UnitOfWork(sessionmaker) as uow:
        dispute_rows = list((await uow.session.execute(select(Dispute))).scalars().all())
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
        session_row = await uow.session.raw.get_one(HourlySession, ids["session"])
    release_ops = [o for o in ops if o.kind == "RELEASE"]
    # Approval reserves at most the 60000 earned amount, exactly once.
    assert sum(o.requested_amount_paise for o in release_ops) <= 60_000
    if dispute_rows:
        assert session_row.status == "DISPUTED"
    else:
        assert session_row.status in {"AUTO_APPROVED", "APPROVED"}


# ---------------------------------------------------------------------------
# §9 real ASGI HTTP flows: party lifecycle, external-payment HTTP paths,
# suspended restricted access and refresh-token survival.
# ---------------------------------------------------------------------------


async def _http_day(
    sessionmaker: Any,
    frozen_clock: Any,
    *,
    worker_id: uuid.UUID,
    employer_id: uuid.UUID,
    mode: str = "ESCROW",
    wage: int = 60_000,
    capture: int | None = None,
    day_status: str = "SCHEDULED",
    payment_state: str = "NOT_DUE",
) -> dict[str, Any]:
    frozen_clock.set(NOW)
    assignment_id, job_id, day_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await add_assignment(
        sessionmaker,
        assignment_id=assignment_id,
        job_id=job_id,
        worker_id=worker_id,
        employer_id=employer_id,
        accepted_at=NOW - dt.timedelta(days=1),
        payment_mode=mode,
        status="booked",
    )
    start = NOW - dt.timedelta(days=1, hours=2)
    await add_workday(
        sessionmaker,
        day_id=day_id,
        assignment_id=assignment_id,
        job_id=job_id,
        start=start,
        end=start + dt.timedelta(hours=8),
    )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, day_id)
        day.agreed_wage_paise = wage
        day.status = day_status
        day.payment_state = payment_state
        if day_status in {"WORK_FINISHED", "APPROVED", "AUTO_APPROVED"}:
            day.work_finished_at = start + dt.timedelta(hours=8)
        if day_status in {"APPROVED", "AUTO_APPROVED"}:
            day.approved_at = start + dt.timedelta(hours=9)
            day.approved_by = "employer"
    tranche_id = None
    if mode == "ESCROW":
        tranche_id = await _funded_tranche(
            sessionmaker,
            assignment_id=assignment_id,
            worker=worker_id,
            now=NOW,
            capture=capture if capture is not None else wage,
            work_day_id=day_id,
        )
    return {
        "assignment": assignment_id,
        "job": job_id,
        "day": day_id,
        "tranche": tranche_id,
    }


async def _http_parties(
    sessionmaker: Any, frozen_clock: Any
) -> tuple[dict[str, Any], dict[str, Any], dict[str, uuid.UUID]]:
    frozen_clock.set(NOW)
    refs = await reference_data(sessionmaker)
    worker_id, worker_sid = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    employer_id, employer_sid = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    return (
        {"user_id": worker_id, "session_id": worker_sid},
        {"user_id": employer_id, "session_id": employer_sid},
        refs,
    )


async def test_http_dispute_lifecycle_for_both_roles(
    sessionmaker: Any, truncate_tables: None, test_settings: Any, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    worker, employer, _refs = await _http_parties(sessionmaker, frozen_clock)
    ids = await _http_day(
        sessionmaker, frozen_clock, worker_id=worker["user_id"], employer_id=employer["user_id"]
    )
    stranger_id, stranger_sid = await make_worker(sessionmaker, now=frozen_clock.now(), refs=_refs)
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        w_headers = auth_headers(settings, worker["user_id"], worker["session_id"], frozen_clock)
        e_headers = auth_headers(
            settings, employer["user_id"], employer["session_id"], frozen_clock
        )
        s_headers = auth_headers(settings, stranger_id, stranger_sid, frozen_clock)

        raised = await client.post(
            "/api/v1/disputes",
            json={
                "unit_type": "work_day",
                "unit_id": str(ids["day"]),
                "kind": "FINANCIAL",
                "category": "wrong_amount",
                "description": "The payment does not match the agreed wage.",
            },
            headers={**w_headers, "Idempotency-Key": "http-raise-0001"},
        )
        assert raised.status_code == 201, raised.text
        dispute = raised.json()
        assert dispute["kind"] == "FINANCIAL" and dispute["status"] == "OPEN"
        dispute_id = dispute["id"]

        replay = await client.post(
            "/api/v1/disputes",
            json={
                "unit_type": "work_day",
                "unit_id": str(ids["day"]),
                "kind": "FINANCIAL",
                "category": "wrong_amount",
                "description": "The payment does not match the agreed wage.",
            },
            headers={**w_headers, "Idempotency-Key": "http-raise-0001"},
        )
        assert replay.status_code == 201 and replay.json()["id"] == dispute_id

        message = await client.post(
            f"/api/v1/disputes/{dispute_id}/messages",
            json={"body": "I worked the full shift; the amount is short."},
            headers={**e_headers, "Idempotency-Key": "http-message-0001"},
        )
        assert message.status_code == 201, message.text

        detail = await client.get(f"/api/v1/disputes/{dispute_id}", headers=w_headers)
        assert detail.status_code == 200
        assert [m["body"] for m in detail.json()["messages"]] == [
            "I worked the full shift; the amount is short."
        ]
        mine = await client.get("/api/v1/me/disputes", headers=e_headers)
        assert mine.status_code == 200
        assert [d["id"] for d in mine.json()] == [dispute_id]

        # Evidence: worker attaches a clean dispute_evidence file; the
        # employer receives a 60-second signed URL (counterparty access).
        file_row = File(
            id=uuid.uuid4(),
            owner_user_id=worker["user_id"],
            purpose="dispute_evidence",
            storage_key="final/" + "d" * 64,
            content_type="image/png",
            size_bytes=10,
            sha256="d" * 64,
            scanned_status="clean",
            scan_sha256="d" * 64,
            is_private=True,
        )
        # OD-7: seed real image bytes at the original key so the endpoint
        # derives the sanitized derivative (the original is never signed).
        import base64
        from contextlib import suppress

        from app.modules.users.storage import make_storage

        with suppress(FileExistsError):
            await make_storage(settings).put_final(
                file_row.storage_key,
                base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="
                ),
            )
        async with UnitOfWork(sessionmaker) as uow:
            uow.session.raw.add(file_row)
        attached = await client.post(
            f"/api/v1/disputes/{dispute_id}/evidence",
            json={"file_id": str(file_row.id), "note": "timesheet photo"},
            headers={**w_headers, "Idempotency-Key": "http-evidence-0001"},
        )
        assert attached.status_code == 201, attached.text
        evidence_id = attached.json()["id"]
        url = await client.get(
            f"/api/v1/disputes/{dispute_id}/evidence/{evidence_id}/url", headers=e_headers
        )
        assert url.status_code == 200, url.text
        assert url.json()["download_url"]
        assert int(url.json()["expires_at"]) == int(NOW.timestamp()) + 60

        # Existence hiding: stranger and missing-dispute responses match.
        stranger_detail = await client.get(f"/api/v1/disputes/{dispute_id}", headers=s_headers)
        missing_detail = await client.get(f"/api/v1/disputes/{uuid.uuid4()}", headers=s_headers)
        assert stranger_detail.status_code == 404
        assert missing_detail.status_code == 404
        stranger_body = stranger_detail.json()["error"]
        missing_body = missing_detail.json()["error"]
        stranger_body.pop("request_id", None)
        missing_body.pop("request_id", None)
        assert stranger_body == missing_body


async def test_http_record_only_declare_confirm_contest_for_both_roles(
    sessionmaker: Any, truncate_tables: None, test_settings: Any, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    worker, employer, _refs = await _http_parties(sessionmaker, frozen_clock)
    ids = await _http_day(
        sessionmaker,
        frozen_clock,
        worker_id=worker["user_id"],
        employer_id=employer["user_id"],
        mode="RECORD_ONLY",
        day_status="APPROVED",
        payment_state="DUE",
    )
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    declaration_body = {
        "amount_paise": 60_000,
        "method": "CASH",
        "masked_reference": "**cash",
    }
    async with app.router.lifespan_context(app), client_for(app) as client:
        w_headers = auth_headers(settings, worker["user_id"], worker["session_id"], frozen_clock)
        e_headers = auth_headers(
            settings, employer["user_id"], employer["session_id"], frozen_clock
        )
        declared = await client.post(
            f"/api/v1/work-days/{ids['day']}/external-payments",
            json=declaration_body,
            headers={**e_headers, "Idempotency-Key": "http-declare-0001"},
        )
        assert declared.status_code == 201, declared.text
        declaration_id = declared.json()["id"]
        confirmed = await client.post(
            f"/api/v1/external-payments/{declaration_id}/confirm",
            headers={**w_headers, "Idempotency-Key": "http-confirm-0001"},
        )
        assert confirmed.status_code == 200, confirmed.text

    async with UnitOfWork(sessionmaker) as uow:
        record = (
            await uow.session.execute(
                select(ExternalPaymentRecord).where(ExternalPaymentRecord.work_day_id == ids["day"])
            )
        ).scalar_one()
        assert record.state == "SETTLED" and record.confirmed_total_paise == 60_000

    # Second obligation: worker reports receipt, employer contests it.
    ids2 = await _http_day(
        sessionmaker,
        frozen_clock,
        worker_id=worker["user_id"],
        employer_id=employer["user_id"],
        mode="RECORD_ONLY",
        day_status="APPROVED",
        payment_state="DUE",
    )
    async with app.router.lifespan_context(app), client_for(app) as client:
        declared2 = await client.post(
            f"/api/v1/work-days/{ids2['day']}/external-payments",
            json=declaration_body,
            headers={**w_headers, "Idempotency-Key": "http-declare-0002"},
        )
        assert declared2.status_code == 201, declared2.text
        contested = await client.post(
            f"/api/v1/external-payments/{declared2.json()['id']}/contest",
            headers={**e_headers, "Idempotency-Key": "http-contest-0001"},
        )
        assert contested.status_code == 200, contested.text
        history = await client.get("/api/v1/me/payments", headers=w_headers)
        assert history.status_code == 200, history.text


async def test_http_suspended_restricted_access_survives_token_expiry_via_refresh(
    sessionmaker: Any, truncate_tables: None, test_settings: Any, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    worker, employer, _refs = await _http_parties(sessionmaker, frozen_clock)
    ids = await _http_day(
        sessionmaker, frozen_clock, worker_id=worker["user_id"], employer_id=employer["user_id"]
    )
    raw_refresh = "suspended-worker-refresh-token-0001"
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            AuthSession(
                id=uuid.uuid4(),
                user_id=worker["user_id"],
                family_id=uuid.uuid4(),
                token_hash=hashlib.sha256(raw_refresh.encode()).hexdigest(),
                auth_method="otp",
                issued_at=NOW,
                expires_at=NOW + dt.timedelta(days=30),
            )
        )
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    w_headers = auth_headers(settings, worker["user_id"], worker["session_id"], frozen_clock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        raised = await client.post(
            "/api/v1/disputes",
            json={
                "unit_type": "work_day",
                "unit_id": str(ids["day"]),
                "kind": "FINANCIAL",
                "category": "wrong_amount",
                "description": "The payment does not match the agreed wage.",
            },
            headers={**w_headers, "Idempotency-Key": "http-suspended-raise"},
        )
        assert raised.status_code == 201, raised.text
        dispute_id = raised.json()["id"]

        # Suspend the worker; the live token still reaches the confined surface.
        async with UnitOfWork(sessionmaker) as uow:
            row = await uow.session.raw.get_one(User, worker["user_id"])
            row.status = "suspended"
        mine = await client.get("/api/v1/me/disputes", headers=w_headers)
        assert mine.status_code == 200 and [d["id"] for d in mine.json()] == [dispute_id]

        # Access token expires (15 min TTL); refresh rotates a restricted one.
        frozen_clock.set(NOW + dt.timedelta(minutes=16))
        expired = await client.get("/api/v1/me/disputes", headers=w_headers)
        assert expired.status_code == 401
        refreshed = await client.post("/api/v1/auth/refresh", json={"refresh_token": raw_refresh})
        assert refreshed.status_code == 200, refreshed.text
        new_access = refreshed.json()["access_token"]
        new_headers = {"Authorization": f"Bearer {new_access}"}
        mine2 = await client.get("/api/v1/me/disputes", headers=new_headers)
        assert mine2.status_code == 200 and [d["id"] for d in mine2.json()] == [dispute_id]

        # The confined surface still works (party message, D-17-H)...
        message = await client.post(
            f"/api/v1/disputes/{dispute_id}/messages",
            json={"body": "Please review the attendance record."},
            headers={**new_headers, "Idempotency-Key": "http-suspended-msg"},
        )
        assert message.status_code == 201, message.text
        # ...while the normal active-only surface stays closed.
        payout = await client.get("/api/v1/me/payout-account", headers=new_headers)
        assert payout.status_code == 401
        jobs = await client.get("/api/v1/me/jobs", headers=new_headers)
        assert jobs.status_code == 401
        # Refresh-token replay is refused (rotation integrity unchanged).
        replay = await client.post("/api/v1/auth/refresh", json={"refresh_token": raw_refresh})
        assert replay.status_code == 401


async def test_http_suspended_without_phone_verification_cannot_refresh(
    sessionmaker: Any, truncate_tables: None, test_settings: Any, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    worker, _employer, _refs = await _http_parties(sessionmaker, frozen_clock)
    raw_refresh = "suspended-unverified-refresh-token"
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            AuthSession(
                id=uuid.uuid4(),
                user_id=worker["user_id"],
                family_id=uuid.uuid4(),
                token_hash=hashlib.sha256(raw_refresh.encode()).hexdigest(),
                auth_method="otp",
                issued_at=NOW,
                expires_at=NOW + dt.timedelta(days=30),
            )
        )
        row = await uow.session.raw.get_one(User, worker["user_id"])
        row.status = "suspended"
        row.phone_verified_at = None
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        refreshed = await client.post("/api/v1/auth/refresh", json={"refresh_token": raw_refresh})
        assert refreshed.status_code == 401
        # And restricted access itself refuses unverified suspended accounts.
        unverified_headers = auth_headers(
            settings, worker["user_id"], worker["session_id"], frozen_clock
        )
        mine = await client.get("/api/v1/me/disputes", headers=unverified_headers)
        assert mine.status_code == 401


# ---------------------------------------------------------------------------
# §10 evidence security. The five-per-party cap under 8-way concurrency is
# already proven by test_evidence_cap_five_per_party_atomic_under_concurrency
# (test_disputes.py); here: the uniform rejection matrix, sequential cap +
# per-party independence, audit/projection non-exposure, runtime-role probes.
# ---------------------------------------------------------------------------


async def _evidence_dispute(sessionmaker: Any, frozen_clock: Any) -> tuple[Any, Any, uuid.UUID]:
    ids = await daily_booking(sessionmaker, frozen_clock)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    return ids, view, uuid.UUID(view["id"])


async def test_evidence_attach_rejection_matrix_is_uniform(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    worker = ids["worker"]
    digest = hashlib.sha256(b"matrix").hexdigest()

    def variant(label: str, **overrides: Any) -> File:
        fields: dict[str, Any] = {
            "id": uuid.uuid4(),
            "owner_user_id": worker,
            "purpose": "dispute_evidence",
            "storage_key": "final/" + hashlib.sha256(label.encode()).hexdigest(),
            "content_type": "image/png",
            "size_bytes": 10,
            "sha256": digest,
            "scanned_status": "clean",
            "scan_sha256": digest,
            "is_private": True,
        }
        fields.update(overrides)
        return File(**fields)

    now = frozen_clock.now()
    bad_files = [
        variant("purpose", purpose="profile_photo"),
        variant("owner", owner_user_id=ids["employer"]),
        variant("pdf", content_type="application/pdf"),
        variant("text", content_type="text/plain"),
        variant("pending", scanned_status="pending"),
        variant("rejected", scanned_status="rejected"),
        variant("shamismatch", scan_sha256="0" * 64),
        variant("deleted", deleted_at=now),
    ]
    skipped = variant("skipped", scanned_status="skipped", scan_sha256=digest)
    async with UnitOfWork(sessionmaker) as uow:
        for row in [*bad_files, skipped]:
            uow.session.raw.add(row)

    async def attach(file_id: uuid.UUID, *, production: bool = False) -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            return await disputes.attach_evidence(
                uow.session,
                dispute_id,
                actor_id=worker,
                file_id=file_id,
                note="attempt",
                now=now,
                production=production,
            )

    # Every defect class collapses to one non-oracle reason.
    for row in bad_files:
        with pytest.raises(ValidationFailed) as excinfo:
            await attach(row.id)
        assert excinfo.value.details == {"reason": "evidence_file_invalid"}
    with pytest.raises(ValidationFailed) as excinfo:
        await attach(uuid.uuid4())
    assert excinfo.value.details == {"reason": "evidence_file_invalid"}
    # OD-10: a skipped scan is acceptable only outside production.
    with pytest.raises(ValidationFailed):
        await attach(skipped.id, production=True)
    assert (await attach(skipped.id))["file_id"] == str(skipped.id)
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(DisputeEvidence).where(DisputeEvidence.dispute_id == dispute_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1  # only the skipped-scan attach landed


async def test_evidence_sequential_cap_and_per_party_budgets(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    now = frozen_clock.now()
    worker_files = [_file_row(ids["worker"], f"seq-w-{i}") for i in range(6)]
    employer_file = _file_row(ids["employer"], "seq-e-0")
    async with UnitOfWork(sessionmaker) as uow:
        for row in [*worker_files, employer_file]:
            uow.session.raw.add(row)

    async def attach(actor: Any, file_id: uuid.UUID) -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            return await disputes.attach_evidence(
                uow.session,
                dispute_id,
                actor_id=actor,
                file_id=file_id,
                note="n",
                now=now,
                production=False,
            )

    for row in worker_files[:5]:
        await attach(ids["worker"], row.id)
    with pytest.raises(Conflict) as excinfo:
        await attach(ids["worker"], worker_files[5].id)
    assert excinfo.value.details == {"reason": "evidence_limit_reached"}
    # The counterparty budget is independent, and duplicates are refused.
    await attach(ids["employer"], employer_file.id)
    with pytest.raises(Conflict) as excinfo:
        await attach(ids["employer"], employer_file.id)
    assert excinfo.value.details == {"reason": "evidence_duplicate"}


async def test_evidence_audit_and_projections_do_not_expose_internals(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    now = frozen_clock.now()
    file_row = _file_row(ids["worker"], "exposure-0")
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(file_row)
    async with UnitOfWork(sessionmaker) as uow:
        attached = await disputes.attach_evidence(
            uow.session,
            dispute_id,
            actor_id=ids["worker"],
            file_id=file_row.id,
            note="SECRETNOTE-12345",
            now=now,
            production=False,
        )
    evidence_id = uuid.UUID(attached["id"])
    admin_id = await _admin(sessionmaker, role="moderator")
    async with UnitOfWork(sessionmaker) as uow:
        target = await disputes.resolve_evidence_download(
            uow.session,
            dispute_id,
            evidence_id,
            actor_id=admin_id,
            admin_role="moderator",
            production=False,
            storage_backend="local",
        )
        disputes.audit_evidence_access(uow.session, target, now=now)
    async with UnitOfWork(sessionmaker) as uow:
        audits = list(
            (
                await uow.session.execute(
                    select(AuditLog).where(
                        AuditLog.action.in_(["dispute.evidence_added", "dispute.evidence_accessed"])
                    )
                )
            )
            .scalars()
            .all()
        )
        by_action = {row.action: row for row in audits}
        assert by_action["dispute.evidence_added"].after == {"evidence_id": str(evidence_id)}
        assert by_action["dispute.evidence_accessed"].after == {
            "evidence_id": str(evidence_id),
            "file_id": str(file_row.id),
        }
        for row in audits:
            blob = repr(row.after) + repr(row.before)
            assert "SECRETNOTE-12345" not in blob
            assert file_row.storage_key not in blob
            assert file_row.sha256 not in blob
        party_view = await disputes.get_for_party(uow.session, dispute_id, user_id=ids["employer"])
        entries = party_view["evidence"]
        assert len(entries) == 1
        assert set(entries[0]) == {"id", "file_id", "submitted_by", "note", "created_at"}
        assert file_row.storage_key not in repr(entries)
        assert file_row.sha256 not in repr(entries)
        support_view = await disputes.admin_detail(uow.session, dispute_id, actor_role="support")
        assert "evidence" not in support_view
        assert support_view["evidence_count"] == 1


async def test_evidence_runtime_role_cannot_mutate_or_truncate(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_database_url: str
) -> None:
    """§10 probes: real ``mokama_app`` cannot UPDATE/DELETE/TRUNCATE the
    dispute-evidence surface (0009 revoked grants + immutability guards)."""
    from tests.integration.test_honour_merge_gate import _runtime_engine

    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    now = frozen_clock.now()
    file_row = _file_row(ids["worker"], "probe-0")
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(file_row)
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.attach_evidence(
            uow.session,
            dispute_id,
            actor_id=ids["worker"],
            file_id=file_row.id,
            note="probe",
            now=now,
            production=False,
        )
    owner, runtime, password = await _runtime_engine(test_database_url)
    probes = [
        "UPDATE public.dispute_evidence SET note = 'tampered'",
        "DELETE FROM public.dispute_evidence",
        "TRUNCATE public.dispute_evidence",
        "DELETE FROM public.files",
        "TRUNCATE public.files",
        "TRUNCATE public.disputes",
    ]
    try:
        async with runtime.begin() as connection:
            assert await connection.scalar(text("SELECT current_user")) == "mokama_app"
            for statement in probes:
                with pytest.raises(Exception):  # noqa: B017 - any DB refusal is the point
                    await connection.execute(text(statement))
    finally:
        async with owner.begin() as connection:
            command = await connection.scalar(
                text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
                {"password": None},
            )
            await connection.execute(text(command))
        await runtime.dispose()
        await owner.dispose()
        del password
    async with UnitOfWork(sessionmaker) as uow:
        note = await uow.session.scalar(
            select(DisputeEvidence.note).where(DisputeEvidence.dispute_id == dispute_id)
        )
        assert note == "probe"


# ---------------------------------------------------------------------------
# §11 Honour fairness matrix (OD-2). Already proven in test_disputes.py:
# FAVOUR_* + fault -> won+2/lost-5; FAVOUR_* no-fault -> (50,50); SPLIT with
# raiser fault -> audit-only (50,50); frivolous never stacks on a lost -5;
# complaint fault applies the same deltas. Here: raise-alone zero, SPLIT
# with counterparty fault, NEUTRAL with fault, frivolous-only -3, the
# frivolous-but-favoured raiser corner, and replay non-duplication.
# ---------------------------------------------------------------------------


async def _honour_events(sessionmaker: Any) -> list[Any]:
    async with UnitOfWork(sessionmaker) as uow:
        events = list((await uow.session.execute(select(HonourEvent))).scalars().all())
    return events


async def test_honour_raise_message_evidence_alone_score_zero(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    now = frozen_clock.now()
    file_row = _file_row(ids["worker"], "honour-raise-0")
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(file_row)
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.add_message(
            uow.session,
            dispute_id,
            author_id=ids["employer"],
            author_type="employer",
            body="Statement from the employer.",
            now=now,
        )
        await disputes.attach_evidence(
            uow.session,
            dispute_id,
            actor_id=ids["worker"],
            file_id=file_row.id,
            note="timesheet",
            now=now,
            production=False,
        )
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (50, 50)
    assert await _honour_events(sessionmaker) == []


async def test_honour_split_with_counterparty_fault_scores_nobody(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    result = await _decide(
        sessionmaker,
        frozen_clock,
        dispute_id,
        admin,
        _decide_body(
            decision="SPLIT",
            split_worker_pct=70,
            fault_attributed_to_user_id=ids["employer"],
        ),
    )
    # Fault is recorded, but a SPLIT has no winner and no loser (OD-2).
    assert result["fault_finding"] == "fault"
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (50, 50)
    assert await _honour_events(sessionmaker) == []


async def test_honour_neutral_cannot_attribute_fault(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    # NEUTRAL structurally cannot carry a fault finding (coherence matrix),
    # so no Honour win/loss path exists for it at all.
    with pytest.raises(ValidationFailed) as excinfo:
        await _decide(
            sessionmaker,
            frozen_clock,
            dispute_id,
            admin,
            _decide_body(
                decision="NEUTRAL",
                split_worker_pct=None,
                neutral_worker_pct=50,
                fault_attributed_to_user_id=ids["employer"],
            ),
        )
    assert excinfo.value.details == {"reason": "neutral_cannot_attribute_fault"}
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (50, 50)
    assert await _honour_events(sessionmaker) == []


async def test_honour_frivolous_without_fault_applies_minus3_only(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    await _decide(
        sessionmaker,
        frozen_clock,
        dispute_id,
        admin,
        _decide_body(frivolous=True),
    )
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (47, 50)
    events = await _honour_events(sessionmaker)
    assert [(e.event_type, e.user_id) for e in events] == [("dispute_frivolous", ids["worker"])]


async def test_honour_frivolous_favoured_raiser_gets_no_won_credit(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    await _decide(
        sessionmaker,
        frozen_clock,
        dispute_id,
        admin,
        _decide_body(
            decision="FAVOUR_WORKER",
            split_worker_pct=None,
            fault_attributed_to_user_id=ids["employer"],
            frivolous=True,
        ),
    )
    # OD-2 corner: the money favours the raiser, but the explicit frivolous
    # finding suppresses DISPUTE_WON (+2) and applies FRIVOLOUS (-3); the
    # fault party still carries DISPUTE_LOST (-5). No stacking on the raiser.
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (47, 45)
    events = await _honour_events(sessionmaker)
    assert sorted((e.event_type, e.user_id) for e in events) == [
        ("dispute_frivolous", ids["worker"]),
        ("dispute_lost", ids["employer"]),
    ]


async def test_honour_decision_replay_never_double_applies(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    body = _decide_body(
        decision="FAVOUR_WORKER",
        split_worker_pct=None,
        fault_attributed_to_user_id=ids["employer"],
    )
    await _decide(sessionmaker, frozen_clock, dispute_id, admin, body)
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (52, 45)
    replay = await _decide(sessionmaker, frozen_clock, dispute_id, admin, body)
    assert replay["fault_finding"] == "fault"
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (52, 45)
    assert len(await _honour_events(sessionmaker)) == 2


# ---------------------------------------------------------------------------
# §12 scheduler timers, durable admin alerts and outbox localization.
# Direct-handler timer tests already exist in test_disputes_admin.py; here
# the real SchedulerEngine drives the production registry under FrozenClock
# at exact deadlines, the alerts endpoint is proven over HTTP, and dispute
# outbox events are materialized localized through OutboxPublisher.
# ---------------------------------------------------------------------------


async def _scheduled_action(
    sessionmaker: Any, action_type: str, entity_id: uuid.UUID
) -> ScheduledAction:
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(ScheduledAction).where(
                        ScheduledAction.action_type == action_type,
                        ScheduledAction.entity_id == entity_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    row: ScheduledAction = rows[0]
    return row


async def _alert_kinds(sessionmaker: Any) -> dict[str, list[dict[str, Any]]]:
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for row in await _audit_rows(sessionmaker, "dispute.admin_alert"):
        after = dict(row.after or {})
        by_kind.setdefault(str(after.get("kind")), []).append(after)
    return by_kind


def _dispute_engine(sessionmaker: Any, test_settings: Any, frozen_clock: Any) -> SchedulerEngine:
    return SchedulerEngine(
        sessionmaker,
        test_settings,
        frozen_clock,
        _FakeRedis(),  # type: ignore[arg-type]
        production_registry(),
    )


async def test_scheduler_engine_dispute_timers_at_exact_deadlines(
    sessionmaker: Any, truncate_tables: None, test_settings: Any, frozen_clock: Any
) -> None:
    moderator = await _admin(sessionmaker)
    super_admin = await _admin(sessionmaker, role="super_admin")
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.assign(
            uow.session,
            dispute_id,
            admin_id=moderator,
            actor_id=super_admin,
            now=NOW + dt.timedelta(minutes=1),
        )
    engine = _dispute_engine(sessionmaker, test_settings, frozen_clock)
    due = NOW + dt.timedelta(hours=24)

    # Due minus one second: the engine must not fire the response timer.
    frozen_clock.set(due - dt.timedelta(seconds=1))
    await engine.tick()
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.status == "UNDER_REVIEW"
    assert dispute.decided_at is None
    assert (
        await _scheduled_action(sessionmaker, "DISPUTE_RESPONSE_DUE", dispute_id)
    ).status == "pending"
    assert await _audit_rows(sessionmaker, "dispute.response_overdue") == []

    # Exact deadline: response overdue is flagged and notified, never decided.
    frozen_clock.set(due)
    await engine.tick()
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.decided_at is None and dispute.decision is None
    assert (
        await _scheduled_action(sessionmaker, "DISPUTE_RESPONSE_DUE", dispute_id)
    ).status == "done"
    assert len(await _audit_rows(sessionmaker, "dispute.response_overdue")) == 1
    async with UnitOfWork(sessionmaker) as uow:
        outbox = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_type == "dispute.response_due")
                )
            )
            .scalars()
            .all()
        )
    assert [row.payload for row in outbox] == [{"user_id": str(ids["employer"])}]
    kinds = await _alert_kinds(sessionmaker)
    # Assigned moderator is the sole 24h reminder target.
    assert {row["admin_id"] for row in kinds["sla_24h"]} == {str(moderator)}

    # 48h reminder: still only an alert, still no decision.
    frozen_clock.set(NOW + dt.timedelta(hours=48))
    await engine.tick()
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.decided_at is None and dispute.status == "UNDER_REVIEW"
    kinds = await _alert_kinds(sessionmaker)
    assert {row["admin_id"] for row in kinds["sla_48h"]} == {str(moderator)}

    # 72h: escalation alerts super_admins plus the assignee; silence decides nothing.
    frozen_clock.set(NOW + dt.timedelta(hours=72))
    await engine.tick()
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.status == "ESCALATED"
    assert dispute.overdue_flagged_at == NOW + dt.timedelta(hours=72)
    assert dispute.decided_at is None and dispute.decision is None
    kinds = await _alert_kinds(sessionmaker)
    assert {row["admin_id"] for row in kinds["sla_72h_overdue"]} == {
        str(moderator),
        str(super_admin),
    }

    # A later tick is a no-op for every dispute timer: no duplicate effects.
    frozen_clock.set(NOW + dt.timedelta(hours=72, seconds=1))
    await engine.tick()
    assert len(await _audit_rows(sessionmaker, "dispute.response_overdue")) == 1
    kinds = await _alert_kinds(sessionmaker)
    assert len(kinds["sla_24h"]) == 1
    assert len(kinds["sla_48h"]) == 1
    assert len(kinds["sla_72h_overdue"]) == 2


async def test_scheduler_engine_responded_dispute_skips_response_due(
    sessionmaker: Any, truncate_tables: None, test_settings: Any, frozen_clock: Any
) -> None:
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    responded_at = NOW + dt.timedelta(hours=1)
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.add_message(
            uow.session,
            dispute_id,
            author_id=ids["employer"],
            author_type="employer",
            body="Timesheet attached for review.",
            now=responded_at,
        )
    frozen_clock.set(NOW + dt.timedelta(hours=24))
    await _dispute_engine(sessionmaker, test_settings, frozen_clock).tick()
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.responded_at == responded_at
    assert dispute.status == "OPEN"
    action = await _scheduled_action(sessionmaker, "DISPUTE_RESPONSE_DUE", dispute_id)
    assert action.status == "done"
    assert action.result == {"noop": "already_responded"}
    assert await _audit_rows(sessionmaker, "dispute.response_overdue") == []
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_type == "dispute.response_due")
                )
            )
            .scalars()
            .all()
        )
    assert rows == []


async def test_dispute_overdue_digest_dedupes_by_business_date(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    moderator = await _admin(sessionmaker)
    _ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)

    async def schedule_digest(run_at: dt.datetime) -> tuple[Any, dt.date, uuid.UUID]:
        business_date = run_at.astimezone(BUSINESS_TZ).date()
        entity_id = occurrence_entity_id("DISPUTE_OVERDUE_DIGEST", business_date)
        async with UnitOfWork(sessionmaker) as uow:
            result = await scheduler_service.schedule(
                uow.session,
                action_type="DISPUTE_OVERDUE_DIGEST",
                entity_type="scheduler_occurrence",
                entity_id=entity_id,
                run_at=run_at,
            )
        return result, business_date, entity_id

    first_at = NOW + dt.timedelta(hours=80)
    first, first_date, first_entity = await schedule_digest(first_at)
    frozen_clock.set(first_at)
    await _run_handler(
        sessionmaker,
        frozen_clock,
        action_type="DISPUTE_OVERDUE_DIGEST",
        entity_id=first_entity,
        handler=dispute_overdue_digest,
    )
    kinds = await _alert_kinds(sessionmaker)
    assert [(row["admin_id"], row.get("date")) for row in kinds["overdue_digest"]] == [
        (str(moderator), first_date.isoformat())
    ]
    # Same business date materializes the same durable action, never a second.
    replay, replay_date, replay_entity = await schedule_digest(first_at)
    assert replay_date == first_date and replay_entity == first_entity
    assert replay.created is False
    assert replay.action.id == first.action.id
    assert replay.action.status == "done"

    # The next business date gets exactly one new digest alert.
    second_at = first_at + dt.timedelta(days=1)
    _second, second_date, second_entity = await schedule_digest(second_at)
    frozen_clock.set(second_at)
    await _run_handler(
        sessionmaker,
        frozen_clock,
        action_type="DISPUTE_OVERDUE_DIGEST",
        entity_id=second_entity,
        handler=dispute_overdue_digest,
    )
    kinds = await _alert_kinds(sessionmaker)
    assert [row.get("date") for row in kinds["overdue_digest"]] == [
        first_date.isoformat(),
        second_date.isoformat(),
    ]

    # Once resolved, later digest occurrences include nothing.
    admin = await _admin(sessionmaker, role="super_admin")
    await _decide(sessionmaker, frozen_clock, dispute_id, admin, _decide_body())
    third_at = second_at + dt.timedelta(days=1)
    _third, _third_date, third_entity = await schedule_digest(third_at)
    frozen_clock.set(third_at)
    outcome = await _run_handler(
        sessionmaker,
        frozen_clock,
        action_type="DISPUTE_OVERDUE_DIGEST",
        entity_id=third_entity,
        handler=dispute_overdue_digest,
    )
    assert outcome == {"noop": "no_overdue_disputes"}
    assert len((await _alert_kinds(sessionmaker))["overdue_digest"]) == 2


async def test_admin_alerts_endpoint_returns_only_actor_rows(
    sessionmaker: Any, truncate_tables: None, test_settings: Any, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    moderator = await _admin(sessionmaker)
    super_admin = await _admin(sessionmaker, role="super_admin")
    support = await _admin(sessionmaker, role="support")
    _ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)

    settings = app_settings(test_settings)
    auth = AdminAuth(sessionmaker, settings, frozen_clock, HashSlots())

    async def headers_for(actor: uuid.UUID) -> dict[str, str]:
        async with UnitOfWork(sessionmaker) as uow:
            admin = await uow.session.raw.get(AdminUser, actor)
            assert admin is not None
            pair = await auth._issue(uow.session, admin, frozen_clock.now())
            await uow.session.flush()
        return {"Authorization": f"Bearer {pair['access_token']}"}

    moderator_headers = await headers_for(moderator)
    super_headers = await headers_for(super_admin)
    support_headers = await headers_for(support)
    app = create_app(settings, clock=frozen_clock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        unauthenticated = await client.get("/api/v1/admin/disputes/alerts")
        assert unauthenticated.status_code == 401

        mine = await client.get("/api/v1/admin/disputes/alerts", headers=moderator_headers)
        assert mine.status_code == 200, mine.text
        assert mine.headers["cache-control"] == "no-store"
        rows = mine.json()
        assert len(rows) == 1
        assert rows[0]["entity_id"] == str(dispute_id)
        assert rows[0]["details"] == {
            "admin_id": str(moderator),
            "kind": "new_dispute",
            "dispute_id": str(dispute_id),
            "status": "OPEN",
        }

        theirs = await client.get("/api/v1/admin/disputes/alerts", headers=super_headers)
        assert theirs.status_code == 200, theirs.text
        their_rows = theirs.json()
        assert len(their_rows) == 1
        assert their_rows[0]["id"] != rows[0]["id"]
        assert their_rows[0]["details"]["admin_id"] == str(super_admin)

        # Support can read the surface but no alert row is ever targeted at it.
        support_rows = await client.get("/api/v1/admin/disputes/alerts", headers=support_headers)
        assert support_rows.status_code == 200, support_rows.text
        assert support_rows.json() == []


async def _set_user_language(sessionmaker: Any, user_id: uuid.UUID, language: str) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        user = await uow.session.scalar(select(User).where(User.id == user_id).with_for_update())
        assert user is not None
        user.language = language


async def test_outbox_publisher_localizes_dispute_events_per_recipient(
    sessionmaker: Any, truncate_tables: None, test_settings: Any, frozen_clock: Any
) -> None:
    moderator = await _admin(sessionmaker)
    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    await _set_user_language(sessionmaker, ids["worker"], "hi")
    await _set_user_language(sessionmaker, ids["employer"], "or")
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.add_message(
            uow.session,
            dispute_id,
            author_id=ids["employer"],
            author_type="employer",
            body="Attendance explanation SECRETBODY",
            now=NOW + dt.timedelta(minutes=1),
        )
    await _decide(sessionmaker, frozen_clock, dispute_id, moderator, _decide_body())

    # A second dispute covers the English rendering through the same publisher.
    ids_en, _view_en, _dispute_en = await _evidence_dispute(sessionmaker, frozen_clock)
    await _set_user_language(sessionmaker, ids_en["employer"], "en")
    frozen_clock.set(NOW + dt.timedelta(minutes=2))

    publisher = OutboxPublisher(
        sessionmaker,
        test_settings,
        frozen_clock,
        _FakeRedis(),  # type: ignore[arg-type]
    )
    result = await publisher.run_once(batch_size=50)
    assert result["failed"] == 0
    assert result["processed"] >= 5

    async with UnitOfWork(sessionmaker) as uow:
        events = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_type.like("dispute.%"))
                )
            )
            .scalars()
            .all()
        )
        notices = list(
            (
                await uow.session.execute(
                    select(Notification).where(
                        Notification.notification_type.in_(
                            ["dispute_raised", "dispute_message", "dispute_decided"]
                        )
                    )
                )
            )
            .scalars()
            .all()
        )
    assert events and all(event.status == "processed" for event in events)
    assert all(event.payload == {"user_id": event.payload["user_id"]} for event in events)
    assert all("SECRETBODY" not in repr(event.payload) for event in events)
    expected = {
        (str(ids["employer"]), "dispute_raised", "or"),
        (str(ids["worker"]), "dispute_message", "hi"),
        (str(ids["worker"]), "dispute_decided", "hi"),
        (str(ids["employer"]), "dispute_decided", "or"),
        (str(ids_en["employer"]), "dispute_raised", "en"),
    }
    actual = {(str(note.user_id), note.notification_type, note.language) for note in notices}
    assert actual == expected
    for note in notices:
        rendered = render_template(note.notification_type, note.language, {})
        assert note.rendered_title == rendered.title
        assert note.rendered_body == rendered.body
        assert "SECRETBODY" not in (note.rendered_body or "")

    # Processed outbox rows are not reclaimed: a second pass changes nothing.
    again = await publisher.run_once(batch_size=50)
    assert again["processed"] == 0
    async with UnitOfWork(sessionmaker) as uow:
        count = len(
            list(
                (
                    await uow.session.execute(
                        select(Notification).where(
                            Notification.notification_type.in_(
                                ["dispute_raised", "dispute_message", "dispute_decided"]
                            )
                        )
                    )
                )
                .scalars()
                .all()
            )
        )
    assert count == len(expected)


# ---------------------------------------------------------------------------
# §13 work-state recovery (D-17-G). test_no_deadline_extension_on_recovery
# (test_disputes.py) already proves daily WORK_FINISHED + AUTO_APPROVE
# generation-2 re-arm at the original anchor. Here: all three approval
# timers, the APPROVED exact-restore with no re-arm (daily + hourly),
# hourly CLOCKED_OUT recovery, RECORD_ONLY recovery, complaint neutrality.
# ---------------------------------------------------------------------------


async def _schedule_approval_timers(
    sessionmaker: Any, unit_id: uuid.UUID, anchor: dt.datetime
) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        for action_type, offset in (
            ("APPROVAL_REMINDER_12H", dt.timedelta(hours=12)),
            ("APPROVAL_REMINDER_22H", dt.timedelta(hours=22)),
            ("AUTO_APPROVE", dt.timedelta(hours=24)),
        ):
            await scheduler_service.schedule(
                uow.session,
                action_type=action_type,
                entity_type="work_unit",
                entity_id=unit_id,
                run_at=anchor + offset,
            )


async def _timers_by_type(sessionmaker: Any, unit_id: uuid.UUID) -> dict[str, list[Any]]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(ScheduledAction).where(ScheduledAction.entity_id == unit_id)
                )
            )
            .scalars()
            .all()
        )
    by_type: dict[str, list[Any]] = {}
    for row in rows:
        by_type.setdefault(row.action_type, []).append(row)
    return by_type


def _pending(rows: list[Any]) -> list[Any]:
    return [row for row in rows if row.status == "pending"]


async def test_recovery_daily_work_finished_rearms_all_timers_at_original_anchors(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )
    day_id = ids["days"][0]
    async with UnitOfWork(sessionmaker) as uow:
        finished = (await uow.session.raw.get_one(WorkDay, day_id)).work_finished_at
    assert finished is not None
    await _schedule_approval_timers(sessionmaker, day_id, finished)
    admin = await _admin(sessionmaker)

    frozen_clock.set(finished + dt.timedelta(hours=1))
    view = await _raise(sessionmaker, frozen_clock, actor=ids["employer"], unit_id=day_id)
    dispute_id = uuid.UUID(view["id"])
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.pre_dispute_state == "WORK_FINISHED"
    timers = await _timers_by_type(sessionmaker, day_id)
    assert timers["AUTO_APPROVE"][0].status == "cancelled"  # freeze cancels auto-approve
    assert [row.status for row in timers["APPROVAL_REMINDER_12H"]] == ["pending"]

    # Decision lands after every original deadline: recovery restores the
    # exact state and re-arms at the ORIGINAL anchors — no fresh window.
    frozen_clock.set(finished + dt.timedelta(hours=30))
    await _decide(sessionmaker, frozen_clock, dispute_id, admin, _decide_body())
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, day_id)
        assert day.status == "WORK_FINISHED"
        event = (
            await uow.session.execute(
                select(WorkDayEvent).where(
                    WorkDayEvent.event_key == f"dispute:resolved:{dispute_id}"
                )
            )
        ).scalar_one()
        assert (event.before_status, event.after_status) == ("DISPUTED", "WORK_FINISHED")
    timers = await _timers_by_type(sessionmaker, day_id)
    for action_type, offset in (
        ("APPROVAL_REMINDER_12H", dt.timedelta(hours=12)),
        ("APPROVAL_REMINDER_22H", dt.timedelta(hours=22)),
    ):
        pending = _pending(timers[action_type])
        assert len(pending) == 1
        assert pending[0].generation == 1  # never cancelled: the same row survives
        assert pending[0].run_at == finished + offset
    auto_pending = _pending(timers["AUTO_APPROVE"])
    assert len(auto_pending) == 1
    assert auto_pending[0].generation == 2
    assert auto_pending[0].run_at == finished + dt.timedelta(hours=24)


async def test_recovery_daily_approved_restores_exactly_without_rearm(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        day_status="APPROVED",
        payment_state="DUE",
    )
    day_id = ids["days"][0]
    async with UnitOfWork(sessionmaker) as uow:
        finished = (await uow.session.raw.get_one(WorkDay, day_id)).work_finished_at
    assert finished is not None
    await _schedule_approval_timers(sessionmaker, day_id, finished)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=day_id)
    dispute_id = uuid.UUID(view["id"])
    assert (await _dispute_row(sessionmaker, dispute_id)).pre_dispute_state == "APPROVED"
    await _decide(sessionmaker, frozen_clock, dispute_id, admin, _decide_body())
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, day_id)
        assert day.status == "APPROVED"  # exact pre-dispute state, not WORK_FINISHED
    timers = await _timers_by_type(sessionmaker, day_id)
    # APPROVED is past the approval window: nothing is re-armed.
    assert _pending(timers["AUTO_APPROVE"]) == []
    assert timers["AUTO_APPROVE"][0].status == "cancelled"


async def test_recovery_hourly_clocked_out_rearms_at_clock_out_anchor(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await hourly_booking(sessionmaker, frozen_clock, status="CLOCKED_OUT")
    session_id = ids["session"]
    async with UnitOfWork(sessionmaker) as uow:
        clocked_out = (await uow.session.raw.get_one(HourlySession, session_id)).clock_out_at
    assert clocked_out is not None
    await _schedule_approval_timers(sessionmaker, session_id, clocked_out)
    admin = await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_type="session",
        unit_id=session_id,
    )
    dispute_id = uuid.UUID(view["id"])
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.pre_dispute_state == "CLOCKED_OUT"
    async with UnitOfWork(sessionmaker) as uow:
        session_row = await uow.session.raw.get_one(HourlySession, session_id)
        assert session_row.status == "DISPUTED"

    # Decide five hours after clock-out: before the reminder deadlines, so
    # recovery must keep their original anchors and re-arm only AUTO_APPROVE
    # (cancelled at freeze) as generation 2 at clock_out + 24h.
    frozen_clock.set(clocked_out + dt.timedelta(hours=5))
    await _decide(sessionmaker, frozen_clock, dispute_id, admin, _decide_body())
    async with UnitOfWork(sessionmaker) as uow:
        session_row = await uow.session.raw.get_one(HourlySession, session_id)
        assert session_row.status == "CLOCKED_OUT"
        event = (
            await uow.session.execute(
                select(HourlySessionEvent).where(
                    HourlySessionEvent.event_key
                    == f"hourly:{session_id}:dispute_resolved:{dispute_id}"
                )
            )
        ).scalar_one_or_none()
        assert event is not None
        assert (event.before_status, event.after_status) == ("DISPUTED", "CLOCKED_OUT")
    timers = await _timers_by_type(sessionmaker, session_id)
    auto_pending = _pending(timers["AUTO_APPROVE"])
    assert len(auto_pending) == 1
    assert auto_pending[0].generation == 2
    assert auto_pending[0].run_at == clocked_out + dt.timedelta(hours=24)
    for action_type, offset in (
        ("APPROVAL_REMINDER_12H", dt.timedelta(hours=12)),
        ("APPROVAL_REMINDER_22H", dt.timedelta(hours=22)),
    ):
        pending = _pending(timers[action_type])
        assert len(pending) == 1
        assert pending[0].generation == 1
        assert pending[0].run_at == clocked_out + offset


async def test_recovery_hourly_approved_restores_exactly_without_rearm(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await hourly_booking(sessionmaker, frozen_clock, status="APPROVED")
    session_id = ids["session"]
    async with UnitOfWork(sessionmaker) as uow:
        clocked_out = (await uow.session.raw.get_one(HourlySession, session_id)).clock_out_at
    assert clocked_out is not None
    await _schedule_approval_timers(sessionmaker, session_id, clocked_out)
    admin = await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_type="session",
        unit_id=session_id,
    )
    dispute_id = uuid.UUID(view["id"])
    assert (await _dispute_row(sessionmaker, dispute_id)).pre_dispute_state == "APPROVED"
    await _decide(sessionmaker, frozen_clock, dispute_id, admin, _decide_body())
    async with UnitOfWork(sessionmaker) as uow:
        session_row = await uow.session.raw.get_one(HourlySession, session_id)
        assert session_row.status == "APPROVED"
    timers = await _timers_by_type(sessionmaker, session_id)
    assert _pending(timers["AUTO_APPROVE"]) == []
    assert timers["AUTO_APPROVE"][0].status == "cancelled"


async def test_recovery_record_only_work_finished_restores_and_rearms(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        mode="RECORD_ONLY",
        wage=60_000,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )
    day_id = ids["days"][0]
    record_id = await _record_obligation(sessionmaker, ids, agreed=60_000)
    async with UnitOfWork(sessionmaker) as uow:
        finished = (await uow.session.raw.get_one(WorkDay, day_id)).work_finished_at
    assert finished is not None
    await _schedule_approval_timers(sessionmaker, day_id, finished)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=day_id)
    dispute_id = uuid.UUID(view["id"])
    assert (await _dispute_row(sessionmaker, dispute_id)).pre_dispute_state == "WORK_FINISHED"

    frozen_clock.set(finished + dt.timedelta(hours=30))
    await _decide(sessionmaker, frozen_clock, dispute_id, admin, _decide_body())
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, day_id)
        assert day.status == "WORK_FINISHED"
        record = await uow.session.raw.get_one(ExternalPaymentRecord, record_id)
        assert record.balance_paise == 60_000  # floor case: nothing waived or paid
    timers = await _timers_by_type(sessionmaker, day_id)
    auto_pending = _pending(timers["AUTO_APPROVE"])
    assert len(auto_pending) == 1
    assert auto_pending[0].generation == 2
    assert auto_pending[0].run_at == finished + dt.timedelta(hours=24)


async def test_recovery_complaint_never_moves_the_unit(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        day_status="PAID",
        payment_state="SETTLED",
    )
    day_id = ids["days"][0]
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, day_id)
        day.payment_settled_at = NOW - dt.timedelta(hours=2)
    admin = await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_id=day_id,
        kind="COMPLAINT",
    )
    dispute_id = uuid.UUID(view["id"])
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.pre_dispute_state is None  # complaints never freeze the unit
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, day_id)
        assert day.status == "PAID"
    await _decide(
        sessionmaker,
        frozen_clock,
        dispute_id,
        admin,
        _decide_body(
            decision="FAVOUR_EMPLOYER",
            split_worker_pct=None,
            fault_attributed_to_user_id=ids["worker"],
        ),
    )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, day_id)
        assert day.status == "PAID"
        assert day.payment_state == "SETTLED"
    assert await _timers_by_type(sessionmaker, day_id) == {}


# ---------------------------------------------------------------------------
# §14 fault injection and the restricted runtime.
# test_decision_rolls_back_fully_on_honour_failure (test_disputes.py) injects
# at the Honour step; here injection brackets it (settlement reserve first,
# scheduler cancel last) with full-state rollback assertions plus a
# successful retry, and the legitimate lifecycle runs end-to-end under the
# real mokama_app role.
# ---------------------------------------------------------------------------


async def _assert_decision_rolled_back(
    sessionmaker: Any, *, dispute_id: uuid.UUID, day_id: uuid.UUID, tranche_id: uuid.UUID
) -> None:
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.status == "OPEN"
    assert dispute.decision is None
    assert dispute.decided_at is None
    assert dispute.decision_hash is None
    async with UnitOfWork(sessionmaker) as uow:
        assert (
            await uow.session.scalar(
                select(DisputeAllocation).where(DisputeAllocation.dispute_id == dispute_id)
            )
            is None
        )
        assert (
            await uow.session.scalar(
                select(PaymentOperation).where(PaymentOperation.tranche_id == tranche_id)
            )
            is None
        )
        day = await uow.session.raw.get_one(WorkDay, day_id)
        assert day.status == "DISPUTED"  # restore rolled back with the decision
        tranche = await uow.session.raw.get_one(EscrowTranche, tranche_id)
        assert tranche.status == "ON_HOLD_DISPUTE"  # freeze intact, reserve rolled back
        resolved_events = list(
            (
                await uow.session.execute(
                    select(WorkDayEvent).where(
                        WorkDayEvent.event_key == f"dispute:resolved:{dispute_id}"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert resolved_events == []
        decided_audits = list(
            (
                await uow.session.execute(
                    select(AuditLog).where(AuditLog.action == "dispute.decided")
                )
            )
            .scalars()
            .all()
        )
        assert decided_audits == []
    assert await _honour_events(sessionmaker) == []
    timers = await _timers_by_type(sessionmaker, dispute_id)
    assert timers["DISPUTE_SLA_24H"][0].status == "pending"  # timer cancel rolled back


async def test_decision_rolls_back_on_reserve_failure_then_retry_succeeds(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, monkeypatch: Any
) -> None:
    ids = await _od4_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    body = _decide_body(
        decision="FAVOUR_WORKER",
        split_worker_pct=None,
        fault_attributed_to_user_id=ids["employer"],
    )

    async def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("settlement reserve unavailable")

    monkeypatch.setattr("app.modules.payments.settlement.reserve", boom)
    with pytest.raises(RuntimeError, match="settlement reserve unavailable"):
        await _decide(sessionmaker, frozen_clock, dispute_id, admin, body)
    monkeypatch.undo()
    await _assert_decision_rolled_back(
        sessionmaker,
        dispute_id=dispute_id,
        day_id=ids["days"][0],
        tranche_id=ids["tranches"][0],
    )
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (50, 50)

    # The identical decision then executes exactly once.
    result = await _decide(sessionmaker, frozen_clock, dispute_id, admin, body)
    assert result["worker_allocation_paise"] == 100_000
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (52, 45)
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.status == "WORK_FINISHED"
    timers = await _timers_by_type(sessionmaker, dispute_id)
    assert timers["DISPUTE_SLA_24H"][0].status == "cancelled"


async def test_decision_rolls_back_on_late_timer_cancel_failure(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, monkeypatch: Any
) -> None:
    # Injection AFTER honour application (the timer-cancel loop is the last
    # mutating step): even the Honour events must roll back with the decision.
    ids = await _od4_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    body = _decide_body(
        decision="FAVOUR_WORKER",
        split_worker_pct=None,
        fault_attributed_to_user_id=ids["employer"],
    )

    async def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("scheduler unavailable")

    monkeypatch.setattr("app.modules.scheduler.service.cancel", boom)
    with pytest.raises(RuntimeError, match="scheduler unavailable"):
        await _decide(sessionmaker, frozen_clock, dispute_id, admin, body)
    monkeypatch.undo()
    await _assert_decision_rolled_back(
        sessionmaker,
        dispute_id=dispute_id,
        day_id=ids["days"][0],
        tranche_id=ids["tranches"][0],
    )
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (50, 50)

    result = await _decide(sessionmaker, frozen_clock, dispute_id, admin, body)
    assert result["worker_allocation_paise"] == 100_000
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (52, 45)
    assert len(await _honour_events(sessionmaker)) == 2


async def test_dispute_lifecycle_runs_as_restricted_runtime_role(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    test_database_url: str,
    tmp_path: Any,
) -> None:
    """§14: raise -> respond/evidence -> decide -> provider confirmation ->
    SETTLED, every write authenticated as the real ``mokama_app`` role."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.integration.test_escrow_lifecycle import event, publish
    from tests.integration.test_honour_merge_gate import _runtime_engine

    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    file_row = _file_row(ids["worker"], "runtime-life-0")
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(file_row)
    settings = settings_for(test_settings, tmp_path)

    owner, runtime, password = await _runtime_engine(test_database_url)
    runtime_sessions = async_sessionmaker(runtime, expire_on_commit=False, autoflush=False)
    try:
        async with UnitOfWork(runtime_sessions) as uow:
            assert await uow.session.scalar(text("SELECT current_user")) == "mokama_app"

        view = await _raise(
            runtime_sessions, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0]
        )
        dispute_id = uuid.UUID(view["id"])
        async with UnitOfWork(runtime_sessions) as uow:
            await disputes.add_message(
                uow.session,
                dispute_id,
                author_id=ids["employer"],
                author_type="employer",
                body="Employer statement under runtime role.",
                now=frozen_clock.now(),
            )
            await disputes.attach_evidence(
                uow.session,
                dispute_id,
                actor_id=ids["worker"],
                file_id=file_row.id,
                note="runtime evidence",
                now=frozen_clock.now(),
                production=False,
            )
        result = await _decide(
            runtime_sessions,
            frozen_clock,
            dispute_id,
            admin,
            _decide_body(
                decision="FAVOUR_WORKER",
                split_worker_pct=None,
                fault_attributed_to_user_id=ids["employer"],
            ),
        )
        assert result["worker_allocation_paise"] == 60_000
        assert result["employer_allocation_paise"] == 0

        await publish(runtime_sessions, settings, frozen_clock)
        async with UnitOfWork(runtime_sessions) as uow:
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
        assert [(op.kind, op.requested_amount_paise) for op in ops] == [("RELEASE", 60_000)]
        for operation in ops:
            await event(
                runtime_sessions,
                settings,
                frozen_clock,
                kind="release.settled",
                operation_key=operation.operation_key,
                provider_reference=operation.provider_reference,
                amount_paise=operation.requested_amount_paise,
            )
        await publish(runtime_sessions, settings, frozen_clock)
    finally:
        async with owner.begin() as connection:
            command = await connection.scalar(
                text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
                {"password": None},
            )
            await connection.execute(text(command))
        await runtime.dispose()
        await owner.dispose()
        del password

    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.status == "RESOLVED"
    assert dispute.settlement_status == "SETTLED"
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.status == "SCHEDULED"  # exact pre-dispute state restored
        assert day.payment_state == "SETTLED"
        assert day.payment_settled_at is not None
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (52, 45)


# ---------------------------------------------------------------------------
# Prompt 17 final correction §3: maker/checker material-facts binding.
# The proposal payload binds the evidence inventory by stable identity
# (evidence row + immutable file reference) and the party-message identity
# set — not merely a count. Append-only storage makes both sets grow-only;
# system events (assignments, audits, timers) are not bound.
# ---------------------------------------------------------------------------


async def _propose_large(
    sessionmaker: Any, frozen_clock: Any
) -> tuple[dict[str, Any], uuid.UUID, uuid.UUID, uuid.UUID]:
    ids = await _large_booking(sessionmaker, frozen_clock, capture=500_000)
    maker = await _admin(sessionmaker, role="super_admin")
    checker = await _admin(sessionmaker, role="super_admin")
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    proposed = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    assert proposed["state"] == "pending_checker"
    return ids, dispute_id, maker, checker


async def _assert_no_financial_effects(
    sessionmaker: Any, ids: dict[str, Any], dispute_id: uuid.UUID
) -> None:
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.decision is None
    assert dispute.decided_at is None
    assert dispute.status == "OPEN"
    async with UnitOfWork(sessionmaker) as uow:
        assert (
            await uow.session.scalar(
                select(PaymentOperation.id).where(PaymentOperation.tranche_id == ids["tranches"][0])
            )
            is None
        )
        assert (
            await uow.session.scalar(
                select(DisputeAllocation.id).where(DisputeAllocation.dispute_id == dispute_id)
            )
            is None
        )


async def test_party_message_after_proposal_makes_execution_stale(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§3: a material party message after proposal binds the maker stale."""
    ids, dispute_id, maker, checker = await _propose_large(sessionmaker, frozen_clock)
    proposed = await _dispute_row(sessionmaker, dispute_id)
    assert proposed.decision is None
    async with UnitOfWork(sessionmaker) as uow:
        approval = await uow.session.scalar(
            select(AdminActionApproval).where(AdminActionApproval.target_id == dispute_id)
        )
        assert approval is not None
        assert approval.approved_payload["message_ids"] == []
    approval_id = approval.id
    async with UnitOfWork(sessionmaker) as uow:
        message = await disputes.add_message(
            uow.session,
            dispute_id,
            author_id=ids["worker"],
            author_type="worker",
            body="I have a signed attendance sheet for the full day.",
            now=frozen_clock.now(),
        )
    assert message["id"]
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.check_decision(
            uow.session,
            dispute_id,
            approval_id,
            actor_id=checker,
            accept=True,
            now=frozen_clock.now(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as exc:
            await disputes.execute_decision(
                uow.session,
                dispute_id,
                approval_id,
                actor_id=checker,
                now=frozen_clock.now(),
                settings=_settings(),
            )
    assert exc.value.details["reason"] == "decision_facts_changed"
    await _assert_no_financial_effects(sessionmaker, ids, dispute_id)
    # Continuable: a fresh proposal binds the current message set and executes.
    checker2 = await _admin(sessionmaker, role="super_admin")
    proposed2 = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    approval2 = uuid.UUID(proposed2["approval_id"])
    executed = await _check_and_execute(sessionmaker, frozen_clock, dispute_id, approval2, checker2)
    assert executed["state"] == "executed"


async def test_counterparty_evidence_after_proposal_makes_execution_stale(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§3: evidence appended by the other party after proposal binds stale."""
    ids, dispute_id, _maker, checker = await _propose_large(sessionmaker, frozen_clock)
    digest = hashlib.sha256(b"counterparty-after-proposal").hexdigest()
    file_row = File(
        id=uuid.uuid4(),
        owner_user_id=ids["employer"],
        purpose="dispute_evidence",
        storage_key="final/" + hashlib.sha256(b"counterparty-file").hexdigest(),
        content_type="image/png",
        size_bytes=10,
        sha256=digest,
        scanned_status="clean",
        scan_sha256=digest,
        is_private=True,
    )
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(file_row)
    async with UnitOfWork(sessionmaker) as uow:
        attached = await disputes.attach_evidence(
            uow.session,
            dispute_id,
            actor_id=ids["employer"],
            file_id=file_row.id,
            note="counterparty timesheet",
            now=frozen_clock.now(),
            production=False,
        )
    assert attached["file_id"] == str(file_row.id)
    async with UnitOfWork(sessionmaker) as uow:
        approval = await uow.session.scalar(
            select(AdminActionApproval).where(AdminActionApproval.target_id == dispute_id)
        )
        assert approval is not None
        assert approval.approved_payload["evidence_ids"] == []
        approval_id = approval.id
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.check_decision(
            uow.session,
            dispute_id,
            approval_id,
            actor_id=checker,
            accept=True,
            now=frozen_clock.now(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as exc:
            await disputes.execute_decision(
                uow.session,
                dispute_id,
                approval_id,
                actor_id=checker,
                now=frozen_clock.now(),
                settings=_settings(),
            )
    assert exc.value.details["reason"] == "decision_facts_changed"
    await _assert_no_financial_effects(sessionmaker, ids, dispute_id)


async def test_wage_fact_change_after_proposal_makes_execution_stale(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§3: a mutated wage fact (snapshot input) binds the proposal stale."""
    ids, dispute_id, _maker, checker = await _propose_large(sessionmaker, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        approval = await uow.session.scalar(
            select(AdminActionApproval).where(AdminActionApproval.target_id == dispute_id)
        )
        assert approval is not None
        approval_id = approval.id
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.check_decision(
            uow.session,
            dispute_id,
            approval_id,
            actor_id=checker,
            accept=True,
            now=frozen_clock.now(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        day.agreed_wage_paise = 61_000  # material factual change after approval
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as exc:
            await disputes.execute_decision(
                uow.session,
                dispute_id,
                approval_id,
                actor_id=checker,
                now=frozen_clock.now(),
                settings=_settings(),
            )
    assert exc.value.details["reason"] == "decision_facts_changed"
    await _assert_no_financial_effects(sessionmaker, ids, dispute_id)


async def test_nonmaterial_assignment_after_proposal_still_executes(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§3: non-material system events never invalidate a valid approval."""
    _ids, dispute_id, maker, checker = await _propose_large(sessionmaker, frozen_clock)
    assignee = await _admin(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        approval = await uow.session.scalar(
            select(AdminActionApproval).where(AdminActionApproval.target_id == dispute_id)
        )
        assert approval is not None
        approval_id = approval.id
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.assign(
            uow.session,
            dispute_id,
            admin_id=assignee,
            actor_id=maker,
            now=frozen_clock.now(),
        )
    executed = await _check_and_execute(
        sessionmaker, frozen_clock, dispute_id, approval_id, checker
    )
    assert executed["state"] == "executed"
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.status == "RESOLVED"
    assert dispute.assigned_admin_id == assignee


async def test_evidence_rows_are_immutable_for_restricted_runtime(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_database_url: str
) -> None:
    """§3 storage proof: evidence identity cannot be swapped under mokama_app.

    The count-plus-append-only argument rests on the database denying the
    runtime role any UPDATE/DELETE on dispute_evidence (0009 grants +
    immutability trigger), so the bound identity set can only grow.
    """
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.integration.test_honour_merge_gate import _runtime_engine

    ids, _view, dispute_id = await _evidence_dispute(sessionmaker, frozen_clock)
    digest = hashlib.sha256(b"immutable-evidence").hexdigest()
    file_row = File(
        id=uuid.uuid4(),
        owner_user_id=ids["worker"],
        purpose="dispute_evidence",
        storage_key="final/" + hashlib.sha256(b"immutable-file").hexdigest(),
        content_type="image/png",
        size_bytes=10,
        sha256=digest,
        scanned_status="clean",
        scan_sha256=digest,
        is_private=True,
    )
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(file_row)
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.attach_evidence(
            uow.session,
            dispute_id,
            actor_id=ids["worker"],
            file_id=file_row.id,
            note="original note",
            now=frozen_clock.now(),
            production=False,
        )
    owner, runtime, password = await _runtime_engine(test_database_url)
    runtime_sessions = async_sessionmaker(runtime, expire_on_commit=False, autoflush=False)
    try:
        async with UnitOfWork(runtime_sessions) as uow:
            assert await uow.session.scalar(text("SELECT current_user")) == "mokama_app"
        with pytest.raises(DBAPIError):
            async with UnitOfWork(runtime_sessions) as uow:
                await uow.session.execute(
                    text("UPDATE dispute_evidence SET note = 'tampered' WHERE dispute_id = :d"),
                    {"d": dispute_id},
                )
        with pytest.raises(DBAPIError):
            async with UnitOfWork(runtime_sessions) as uow:
                await uow.session.execute(
                    text("DELETE FROM dispute_evidence WHERE dispute_id = :d"),
                    {"d": dispute_id},
                )
    finally:
        async with owner.begin() as connection:
            command = await connection.scalar(
                text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
                {"password": None},
            )
            await connection.execute(text(command))
        await runtime.dispose()
        await owner.dispose()
        del password
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.scalar(
            select(DisputeEvidence).where(DisputeEvidence.dispute_id == dispute_id)
        )
        assert row is not None and row.note == "original note"


# ---------------------------------------------------------------------------
# Prompt 17 final correction §4: complaint-window anchors. Cases A/C/D/E are
# already executed (test_complaint_available_for_every_committed_op_status,
# test_complaint_window_boundary_exactly_72h,
# test_complaint_window_ignores_unrelated_updated_at); B/F/G/H are proven here.
# ---------------------------------------------------------------------------


async def test_complaint_window_anchors_at_settlement_not_op_creation(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§4-B: op created 73h ago, settled 1h ago — complaint still available."""
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        capture=60_000,
        day_status="PAID",
        payment_state="SETTLED",
    )
    async with UnitOfWork(sessionmaker) as uow:
        await settlement.reserve(
            uow.session,
            tranche_id=ids["tranches"][0],
            kind="RELEASE",
            amount_paise=60_000,
            occurrence="old-op-settled-recently",
            actor_id=ids["employer"],
            now=NOW - dt.timedelta(hours=73),
        )
        op = (
            await uow.session.execute(
                select(PaymentOperation).where(PaymentOperation.tranche_id == ids["tranches"][0])
            )
        ).scalar_one()
        op.created_at = NOW - dt.timedelta(hours=73)
        op.status = "SUBMITTED"
        await uow.session.flush()
        op.status = "CONFIRMED"
        op.confirmed_amount_paise = 60_000
        op.confirmed_at = NOW - dt.timedelta(hours=1)  # settled only 1h ago
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        day.payment_settled_at = NOW - dt.timedelta(hours=1)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_id=ids["days"][0],
        kind="COMPLAINT",
    )
    assert view["kind"] == "COMPLAINT" and view["status"] == "OPEN"


async def test_complaint_survives_partial_settlement_with_unresolved_leg(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§4-F: confirmed leg aged out, UNKNOWN leg unresolved — complaint open."""
    ids = await daily_booking(sessionmaker, frozen_clock, capture=100_000)
    async with UnitOfWork(sessionmaker) as uow:
        await settlement.reserve(
            uow.session,
            tranche_id=ids["tranches"][0],
            kind="RELEASE",
            amount_paise=60_000,
            occurrence="aged-confirmed-leg",
            actor_id=ids["employer"],
            now=NOW - dt.timedelta(hours=73),
        )
        await settlement.reserve(
            uow.session,
            tranche_id=ids["tranches"][0],
            kind="RELEASE",
            amount_paise=40_000,
            occurrence="aged-unknown-leg",
            actor_id=ids["employer"],
            now=NOW - dt.timedelta(hours=73),
        )
        ops = list(
            (
                await uow.session.execute(
                    select(PaymentOperation)
                    .where(PaymentOperation.tranche_id == ids["tranches"][0])
                    .order_by(PaymentOperation.requested_amount_paise.desc())
                )
            )
            .scalars()
            .all()
        )
        confirmed_op, unknown_op = ops[0], ops[1]
        for op in (confirmed_op, unknown_op):
            op.created_at = NOW - dt.timedelta(hours=73)
            op.status = "SUBMITTED"
            await uow.session.flush()
        confirmed_op.status = "CONFIRMED"
        confirmed_op.confirmed_amount_paise = 60_000
        confirmed_op.confirmed_at = NOW - dt.timedelta(hours=73)
        unknown_op.status = "UNKNOWN"
    # Fully committed (available 0): financial refused, complaint is the path.
    with pytest.raises(Conflict) as exc:
        await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    assert exc.value.details["reason"] == "financial_fully_committed_use_complaint"
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_id=ids["days"][0],
        kind="COMPLAINT",
    )
    assert view["kind"] == "COMPLAINT" and view["status"] == "OPEN"
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
        assert tranche.status != "ON_HOLD_DISPUTE"  # complaint freezes nothing
        assert (await uow.session.raw.get_one(PaymentOperation, unknown_op.id)).status == "UNKNOWN"


async def test_complaint_window_anchors_at_record_only_confirmation(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§4-G: RECORD_ONLY anchor is the worker-confirmed receipt instant."""
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        mode="RECORD_ONLY",
        wage=60_000,
        day_status="APPROVED",
        payment_state="DUE",
    )
    await _record_obligation(sessionmaker, ids, agreed=60_000)
    async with UnitOfWork(sessionmaker) as uow:
        declared = await pay_service.declare_external_payment(
            uow.session,
            actor_id=ids["employer"],
            unit_id=ids["days"][0],
            unit_type="work_day",
            body=ExternalDeclarationCreate(
                amount_paise=60_000, method="CASH", masked_reference="**cash"
            ),
            now=NOW,
        )
    async with UnitOfWork(sessionmaker) as uow:
        await pay_service.respond_external_payment(
            uow.session,
            actor_id=ids["worker"],
            declaration_id=uuid.UUID(str(declared["id"])),
            decision="confirm",
            now=NOW,
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.status == "PAID" and day.payment_state == "SETTLED"
        assert day.payment_settled_at == NOW  # authoritative confirmation anchor
    frozen_clock.set(NOW + dt.timedelta(hours=71))
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_id=ids["days"][0],
        kind="COMPLAINT",
    )
    assert view["status"] == "OPEN"
    admin = await _admin(sessionmaker)
    await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_WORKER", split_worker_pct=None),
    )
    frozen_clock.set(NOW + dt.timedelta(hours=72))
    with pytest.raises(Conflict) as exc:
        await _raise(
            sessionmaker,
            frozen_clock,
            actor=ids["worker"],
            unit_id=ids["days"][0],
            kind="COMPLAINT",
        )
    assert exc.value.details["reason"] == "complaint_window_closed"
    frozen_clock.set(NOW + dt.timedelta(hours=73))
    with pytest.raises(Conflict) as exc:
        await _raise(
            sessionmaker,
            frozen_clock,
            actor=ids["worker"],
            unit_id=ids["days"][0],
            kind="COMPLAINT",
        )
    assert exc.value.details["reason"] == "complaint_window_closed"


async def test_complaint_opened_before_expiry_decides_after_window_closes(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§4-H: a complaint raised in-window stays actionable after it closes."""
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        day_status="PAID",
        payment_state="SETTLED",
    )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        day.payment_settled_at = NOW - dt.timedelta(hours=71)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_id=ids["days"][0],
        kind="COMPLAINT",
    )
    frozen_clock.set(NOW + dt.timedelta(hours=9))  # settlement + 80h: window closed
    with pytest.raises(Conflict) as exc:
        await _raise(
            sessionmaker,
            frozen_clock,
            actor=ids["worker"],
            unit_id=ids["days"][0],
            kind="COMPLAINT",
            category="other",
        )
    assert exc.value.details["reason"] in {"complaint_window_closed", "dispute_already_open"}
    admin = await _admin(sessionmaker)
    result = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(
            decision="FAVOUR_EMPLOYER",
            split_worker_pct=None,
            fault_attributed_to_user_id=ids["worker"],
        ),
    )
    assert result["settlement_status"] == "NOT_APPLICABLE"
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (45, 52)
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.status == "PAID"  # complaint never rewrites the settled unit
        assert (
            await uow.session.scalar(
                select(PaymentOperation).where(PaymentOperation.tranche_id == ids["tranches"][0])
            )
            is None
        )
