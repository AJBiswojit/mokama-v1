"""Prompt 17 disputes: raise/freeze, adjudication arithmetic, settlement
confirmation and Honour — real PostgreSQL, real concurrent transactions."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict, NotFound
from app.core.uow import UnitOfWork
from app.db.models.disputes import Dispute, DisputeAllocation
from app.db.models.identity import (
    AdminUser,
    EmployerProfile,
    File,
    UserRoleAssignment,
    WorkerProfile,
)
from app.db.models.payments import (
    EscrowTranche,
    FundingOrder,
    PaymentAccount,
    PaymentCapture,
    PaymentOperation,
)
from app.db.models.trust_ops import AuditLog, HonourEvent, OutboxEvent, ScheduledAction
from app.db.models.work import HourlySession, WorkDay
from app.modules.disputes import service as disputes
from app.modules.disputes.schemas import AdminDecide
from app.modules.payments import settlement
from app.modules.reference.settings_registry import BY_KEY
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from tests.integration.test_escrow_lifecycle import event, publish, settings_for
from tests.integration.test_honour_engine import add_assignment, add_user, add_workday

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 20, 6, tzinfo=dt.UTC)
DESC = "The amount paid does not match the work actually performed that day."


class SettingsStub:
    def __init__(self, **overrides: Any) -> None:
        self.overrides = overrides

    async def get(self, key: str) -> Any:
        return self.overrides.get(key, BY_KEY[key].default)


def _settings() -> SettingsStub:
    return SettingsStub()


async def _admin(sessions: Any, role: str = "moderator", **kw: Any) -> uuid.UUID:
    actor = uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            AdminUser(
                id=actor,
                email=f"{actor}@example.test",
                full_name="Dispute Admin",
                role=role,
                password_hash="x" * 60,
                totp_enabled=True,
                review_identity_attested=True,
                **kw,
            )
        )
    return actor


async def _funded_tranche(
    sessions: Any,
    *,
    assignment_id: uuid.UUID,
    worker: uuid.UUID,
    now: dt.datetime,
    capture: int,
    work_day_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None,
    kind: str = "day",
) -> uuid.UUID:
    tranche_id, order_id, capture_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            EscrowTranche(
                id=tranche_id,
                assignment_id=assignment_id,
                payment_mode="ESCROW",
                work_day_id=work_day_id,
                session_id=session_id,
                kind=kind,
                amount_paise=capture,
                platform_fee_paise=0,
                gateway_fee_paise=0,
                status="FUNDED",
                funded_at=now,
                hold_until=now + dt.timedelta(days=30),
            )
        )
        await uow.session.flush()
        uow.session.raw.add(
            FundingOrder(
                id=order_id,
                tranche_id=tranche_id,
                assignment_id=assignment_id,
                provider="mock",
                provider_order_id=f"order-{order_id}",
                attempt_no=1,
                expected_paise=capture,
                currency="INR",
                expires_at=now + dt.timedelta(days=1),
                status="CAPTURED",
            )
        )
        await uow.session.flush()
        uow.session.raw.add(
            PaymentCapture(
                id=capture_id,
                funding_order_id=order_id,
                tranche_id=tranche_id,
                assignment_id=assignment_id,
                provider="mock",
                provider_payment_id=f"pay-{capture_id}",
                actual_paise=capture,
                currency="INR",
                captured_at=now,
                disposition="APPLIED",
                provider_payload_hash="a" * 64,
            )
        )
    return tranche_id


async def daily_booking(
    sessions: Any,
    clock: Any,
    *,
    mode: str = "ESCROW",
    wage: int = 60_000,
    capture: int | None = None,
    day_status: str = "SCHEDULED",
    payment_state: str = "NOT_DUE",
    days: int = 1,
) -> dict[str, Any]:
    clock.set(NOW)
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessions, worker, roles=("worker",))
    await add_user(sessions, employer, roles=("employer",))
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            PaymentAccount(
                user_id=worker,
                provider="mock",
                provider_account_id=f"account:{worker}",
                payout_type="upi",
                masked_identifier="****23",
                kyc_status="verified",
                verified_at=NOW,
            )
        )
    assignment_id, job_id = uuid.uuid4(), uuid.uuid4()
    await add_assignment(
        sessions,
        assignment_id=assignment_id,
        job_id=job_id,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(days=1),
        payment_mode=mode,
        status="booked",
    )
    day_ids: list[uuid.UUID] = []
    tranche_ids: list[uuid.UUID] = []
    for index in range(days):
        day_id = uuid.uuid4()
        start = NOW - dt.timedelta(days=1 - index, hours=2)
        end = start + dt.timedelta(hours=8)
        await add_workday(
            sessions,
            day_id=day_id,
            assignment_id=assignment_id,
            job_id=job_id,
            start=start,
            end=end,
        )
        async with UnitOfWork(sessions) as uow:
            day = await uow.session.raw.get_one(WorkDay, day_id)
            day.agreed_wage_paise = wage
            day.status = day_status
            day.payment_state = payment_state
            if day_status in {"WORK_FINISHED", "APPROVED", "AUTO_APPROVED"}:
                day.work_finished_at = start + dt.timedelta(hours=8)
            if day_status in {"APPROVED", "AUTO_APPROVED"}:
                day.approved_at = start + dt.timedelta(hours=9)
                day.approved_by = "employer"
        if mode == "ESCROW":
            tranche_ids.append(
                await _funded_tranche(
                    sessions,
                    assignment_id=assignment_id,
                    worker=worker,
                    now=NOW,
                    capture=capture if capture is not None else wage,
                    work_day_id=day_id,
                )
            )
        day_ids.append(day_id)
    return {
        "worker": worker,
        "employer": employer,
        "assignment": assignment_id,
        "job": job_id,
        "days": day_ids,
        "tranches": tranche_ids,
    }


async def hourly_booking(
    sessions: Any,
    clock: Any,
    *,
    rate: int = 60_000,
    payable_minutes: int = 60,
    max_minutes: int = 120,
    captures: list[int] | None = None,
    status: str = "CLOCKED_OUT",
) -> dict[str, Any]:
    clock.set(NOW)
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessions, worker, roles=("worker",))
    await add_user(sessions, employer, roles=("employer",))
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            PaymentAccount(
                user_id=worker,
                provider="mock",
                provider_account_id=f"account:{worker}",
                payout_type="upi",
                masked_identifier="****23",
                kyc_status="verified",
                verified_at=NOW,
            )
        )
        # add_user leaves role assignments in their default state; hourly
        # lifecycle entry points require an active worker role.
        roles_rows = list(
            (
                await uow.session.execute(
                    select(UserRoleAssignment).where(UserRoleAssignment.user_id == worker)
                )
            )
            .scalars()
            .all()
        )
        for role_row in roles_rows:
            role_row.role_status = "active"
    assignment_id, job_id, session_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await add_assignment(
        sessions,
        assignment_id=assignment_id,
        job_id=job_id,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(days=1),
        payment_mode="ESCROW",
        status="booked",
    )
    start = NOW - dt.timedelta(hours=3)
    end = NOW - dt.timedelta(hours=1)
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            HourlySession(
                id=session_id,
                assignment_id=assignment_id,
                job_id=job_id,
                work_date=start.date(),
                scheduled_start_at=start,
                scheduled_end_at=start + dt.timedelta(hours=2),
                status=status,
                payment_state="DUE" if status in {"CLOCKED_OUT", "APPROVED"} else "NOT_DUE",
                clock_in_at=start,
                clock_out_at=end if status != "CLOCKED_IN" else None,
                max_minutes=max_minutes,
                worked_minutes=payable_minutes if status != "CLOCKED_IN" else None,
                payable_minutes=payable_minutes if status != "CLOCKED_IN" else None,
                rate_per_hour_paise=rate,
                computed_amount_paise=rate * max_minutes // 60,
                final_amount_paise=(rate * payable_minutes // 60 if status == "APPROVED" else None),
                approved_at=end if status == "APPROVED" else None,
                approved_by="employer" if status == "APPROVED" else None,
            )
        )
    tranche_ids: list[uuid.UUID] = []
    for index, capture in enumerate(captures or [rate * max_minutes // 60]):
        tranche_ids.append(
            await _funded_tranche(
                sessions,
                assignment_id=assignment_id,
                worker=worker,
                now=NOW,
                capture=capture,
                session_id=session_id,
                kind="hourly" if index == 0 else "topup",
            )
        )
    return {
        "worker": worker,
        "employer": employer,
        "assignment": assignment_id,
        "job": job_id,
        "session": session_id,
        "tranches": tranche_ids,
    }


async def _raise(
    sessions: Any,
    clock: Any,
    *,
    actor: uuid.UUID,
    unit_type: str = "work_day",
    unit_id: uuid.UUID,
    kind: str = "FINANCIAL",
    category: str = "wrong_amount",
    settings: Any = None,
) -> dict[str, Any]:
    async with UnitOfWork(sessions) as uow:
        result = await disputes.raise_dispute(
            uow.session,
            actor_id=actor,
            unit_type=unit_type,
            unit_id=unit_id,
            kind=kind,
            category=category,
            description=DESC,
            now=clock.now(),
            settings=settings or _settings(),
        )
    return result


def _decide_body(**overrides: Any) -> AdminDecide:
    values: dict[str, Any] = {
        "decision": "SPLIT",
        "split_worker_pct": 50,
        "decision_note": "Reviewed both statements, attendance and payment records.",
        "evidence_assessment": "Attendance records support the recorded hours.",
    }
    values.update(overrides)
    return AdminDecide(**values)


async def _decide(
    sessions: Any,
    clock: Any,
    dispute_id: uuid.UUID,
    actor: uuid.UUID,
    body: AdminDecide,
    settings: Any = None,
) -> dict[str, Any]:
    async with UnitOfWork(sessions) as uow:
        result = await disputes.decide(
            uow.session,
            dispute_id,
            actor_id=actor,
            body=body,
            now=clock.now(),
            settings=settings or _settings(),
        )
    return result


async def _scores(sessions: Any, worker: uuid.UUID, employer: uuid.UUID) -> tuple[int, int]:
    async with UnitOfWork(sessions) as uow:
        wp = await uow.session.scalar(
            select(WorkerProfile.honour_score).where(WorkerProfile.user_id == worker)
        )
        ep = await uow.session.scalar(
            select(EmployerProfile.honour_score).where(EmployerProfile.user_id == employer)
        )
    return int(wp), int(ep)


async def _dispute_row(sessions: Any, dispute_id: uuid.UUID) -> Dispute:
    async with UnitOfWork(sessions) as uow:
        row = await uow.session.raw.get_one(Dispute, dispute_id)
    return row


async def _confirm_all(sessions: Any, settings: Any, clock: Any) -> None:
    await publish(sessions, settings, clock)
    async with UnitOfWork(sessions) as uow:
        ops = list(
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.status == "SUBMITTED")
                )
            )
            .scalars()
            .all()
        )
    for operation in ops:
        kind = "release.settled" if operation.kind == "RELEASE" else "refund.processed"
        await event(
            sessions,
            settings,
            clock,
            kind=kind,
            operation_key=operation.operation_key,
            provider_reference=operation.provider_reference,
            amount_paise=operation.requested_amount_paise,
        )
    await publish(sessions, settings, clock)


# ---------------------------------------------------------------------------
# Raise / freeze / eligibility
# ---------------------------------------------------------------------------


async def test_financial_raise_freezes_disputes_unit_and_arms_timers(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    admin2 = await _admin(sessionmaker, role="super_admin")
    # An AUTO_APPROVE timer exists pre-dispute and must be cancelled by freeze.
    async with UnitOfWork(sessionmaker) as uow:
        from app.modules.scheduler import service as scheduler

        await scheduler.schedule(
            uow.session,
            action_type="AUTO_APPROVE",
            entity_type="work_unit",
            entity_id=ids["days"][0],
            run_at=NOW + dt.timedelta(hours=20),
        )
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
        assert tranche.status == "ON_HOLD_DISPUTE"
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.status == "DISPUTED"
        dispute = await uow.session.raw.get_one(Dispute, dispute_id)
        assert dispute.pre_dispute_state == "SCHEDULED"
        assert dispute.status == "OPEN"
        assert dispute.response_due_at == NOW + dt.timedelta(hours=24)
        assert dispute.sla_due_at == NOW + dt.timedelta(hours=72)
        actions = list(
            (
                await uow.session.execute(
                    select(ScheduledAction).where(ScheduledAction.entity_id == dispute_id)
                )
            )
            .scalars()
            .all()
        )
        by_type = {a.action_type: a for a in actions}
        assert set(by_type) == {
            "DISPUTE_RESPONSE_DUE",
            "DISPUTE_SLA_24H",
            "DISPUTE_SLA_48H",
            "DISPUTE_SLA_72H",
        }
        assert all(a.status == "pending" for a in actions)
        auto = await uow.session.scalar(
            select(ScheduledAction).where(
                ScheduledAction.action_type == "AUTO_APPROVE",
                ScheduledAction.entity_id == ids["days"][0],
            )
        )
        assert auto is not None and auto.status == "cancelled"
        outbox = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_type == "dispute.raised")
                )
            )
            .scalars()
            .all()
        )
        assert {r.payload["user_id"] for r in outbox} == {str(ids["employer"])}
        alerts = list(
            (
                await uow.session.execute(
                    select(AuditLog).where(AuditLog.action == "dispute.admin_alert")
                )
            )
            .scalars()
            .all()
        )
        assert {str(r.after["admin_id"]) for r in alerts} == {str(admin), str(admin2)}
        assert all(r.after["kind"] == "new_dispute" for r in alerts)


async def test_raise_eligibility_matrix(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        day_status="APPROVED",
        payment_state="DUE",
    )
    stranger = uuid.uuid4()
    await add_user(sessionmaker, stranger, roles=("worker",))
    # Non-party access is indistinguishable from a missing dispute (§9).
    with pytest.raises(NotFound):
        await _raise(sessionmaker, frozen_clock, actor=stranger, unit_id=ids["days"][0])
    view = await _raise(sessionmaker, frozen_clock, actor=ids["employer"], unit_id=ids["days"][0])
    assert view["raised_by_role"] == "employer"
    assert view["against_user_id"] == str(ids["worker"])
    with pytest.raises(Conflict) as dup:
        await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    assert dup.value.details["reason"] == "dispute_already_open"


async def test_concurrent_raise_by_both_parties_creates_one_dispute(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)

    async def attempt(actor: uuid.UUID) -> Any:
        try:
            return await _raise(sessionmaker, frozen_clock, actor=actor, unit_id=ids["days"][0])
        except Conflict as exc:
            return exc

    results = await asyncio.gather(attempt(ids["worker"]), attempt(ids["employer"]))
    successes = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, Conflict)]
    assert len(successes) == 1 and len(conflicts) == 1
    async with UnitOfWork(sessionmaker) as uow:
        rows = list((await uow.session.execute(select(Dispute))).scalars().all())
        assert len(rows) == 1


async def test_paid_unit_requires_complaint_not_financial(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        day_status="PAID",
        payment_state="SETTLED",
    )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        day.payment_settled_at = NOW - dt.timedelta(hours=10)
    with pytest.raises(Conflict) as exc:
        await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    assert exc.value.details["reason"] == "unit_settled_use_complaint"
    await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_id=ids["days"][0],
        kind="COMPLAINT",
        category="wrong_amount",
    )
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
        assert tranche.status == "FUNDED"  # complaints never freeze
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.status == "PAID"  # complaints never rewrite settled units


async def test_fully_committed_financial_raise_is_refused_to_complaint(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        await settlement.reserve(
            uow.session,
            tranche_id=ids["tranches"][0],
            kind="RELEASE",
            amount_paise=60_000,
            occurrence="pre-dispute-release",
            actor_id=ids["employer"],
            now=NOW,
        )
    with pytest.raises(Conflict) as exc:
        await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    assert exc.value.details["reason"] == "financial_fully_committed_use_complaint"
    # The committed portion is complaintable immediately (correction A).
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_id=ids["days"][0],
        kind="COMPLAINT",
    )
    assert view["kind"] == "COMPLAINT"


# ---------------------------------------------------------------------------
# Decision arithmetic / Honour / settlement
# ---------------------------------------------------------------------------


async def test_od4_example_split_on_contested_remainder_only(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, tmp_path: Any, test_settings: Any
) -> None:
    # Wage/earned 60000 (finished day), captured 100000: protected 60000,
    # contested 40000; SPLIT 50% -> worker 80000, employer refund 20000.
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        wage=60_000,
        capture=100_000,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )
    admin = await _admin(sessionmaker)
    settings = settings_for(test_settings, tmp_path)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), admin, _decide_body())
    assert result["eligible_adjudicable_paise"] == 40_000
    assert result["worker_allocation_paise"] == 80_000
    assert result["employer_allocation_paise"] == 20_000
    assert result["settlement_status"] == "PENDING"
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
        assert len(rows) == 1
        row = rows[0]
        assert (row.captured_paise, row.protected_paise, row.eligible_paise) == (
            100_000,
            60_000,
            40_000,
        )
        assert (row.worker_new_paise, row.employer_refund_paise) == (80_000, 20_000)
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
            ("REFUND", 20_000),
            ("RELEASE", 80_000),
        ]
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.status == "WORK_FINISHED"  # restored, never PAID at decision
        assert day.payment_state != "SETTLED"
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (50, 50)
    # Confirm both legs: only now may the unit settle.
    await _confirm_all(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        dispute = await uow.session.raw.get_one(Dispute, uuid.UUID(view["id"]))
        assert dispute.settlement_status == "SETTLED"
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.payment_state == "SETTLED"
        assert day.payment_settled_at is not None


async def test_favour_worker_with_employer_fault_honour(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(
            decision="FAVOUR_WORKER",
            split_worker_pct=None,
            fault_attributed_to_user_id=ids["employer"],
        ),
    )
    assert result["worker_allocation_paise"] == 60_000
    assert result["employer_allocation_paise"] == 0
    assert result["fault_finding"] == "fault"
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (52, 45)
    async with UnitOfWork(sessionmaker) as uow:
        events = list((await uow.session.execute(select(HonourEvent))).scalars().all())
        assert sorted(e.event_type for e in events) == ["dispute_lost", "dispute_won"]


async def test_favour_employer_no_fault_never_erases_earned_floor(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["employer"], unit_id=ids["days"][0])
    result = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_EMPLOYER", split_worker_pct=None),
    )
    # Everything captured is protected earned wage: nothing is refunded.
    assert result["eligible_adjudicable_paise"] == 0
    assert result["worker_allocation_paise"] == 60_000
    assert result["employer_allocation_paise"] == 0
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (50, 50)


async def test_split_fault_is_audit_only_no_win_loss(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(fault_attributed_to_user_id=ids["worker"]),
    )
    assert result["fault_finding"] == "fault"
    assert result["fault_attributed_to_user_id"] == str(ids["worker"])
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (50, 50)


async def test_frivolous_never_stacks_with_stronger_lost_deduction(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(
            decision="FAVOUR_EMPLOYER",
            split_worker_pct=None,
            fault_attributed_to_user_id=ids["worker"],
            frivolous=True,
        ),
    )
    # Lost (-5) is stronger than frivolous (-3): exactly one event for the raiser.
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (45, 52)
    async with UnitOfWork(sessionmaker) as uow:
        events = list((await uow.session.execute(select(HonourEvent))).scalars().all())
        assert sorted(e.event_type for e in events) == ["dispute_lost", "dispute_won"]
        dispute = await uow.session.raw.get_one(Dispute, uuid.UUID(view["id"]))
        assert dispute.frivolous_flag is True  # finding itself is still recorded


async def test_decision_replay_idempotent_and_conflict_fails_unchanged(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    first = await _decide(sessionmaker, frozen_clock, dispute_id, admin, _decide_body())
    replay = await _decide(sessionmaker, frozen_clock, dispute_id, admin, _decide_body())
    assert replay["decided_at"] == first["decided_at"]  # stored outcome, not re-decided
    assert replay["worker_allocation_paise"] == first["worker_allocation_paise"] == 30_000
    # Settlement progress evolves independently of the immutable decision.
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.decision == "SPLIT"
    with pytest.raises(Conflict) as exc:
        await _decide(
            sessionmaker,
            frozen_clock,
            dispute_id,
            admin,
            _decide_body(split_worker_pct=60),
        )
    assert exc.value.details["reason"] == "dispute_decision_conflict"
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
        assert len(ops) == 2  # one release + one refund, never duplicated
        rows = list(
            (
                await uow.session.execute(
                    select(DisputeAllocation).where(DisputeAllocation.dispute_id == dispute_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1


async def test_decision_rolls_back_fully_on_honour_failure(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, monkeypatch: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])

    async def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("honour unavailable")

    monkeypatch.setattr("app.modules.honour.service.apply_event", boom)
    with pytest.raises(RuntimeError):
        await _decide(
            sessionmaker,
            frozen_clock,
            dispute_id,
            admin,
            _decide_body(
                decision="FAVOUR_WORKER",
                split_worker_pct=None,
                fault_attributed_to_user_id=ids["employer"],
            ),
        )
    monkeypatch.undo()
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.status == "OPEN"
    assert dispute.decision is None
    async with UnitOfWork(sessionmaker) as uow:
        assert (
            await uow.session.scalar(
                select(DisputeAllocation).where(DisputeAllocation.dispute_id == dispute_id)
            )
            is None
        )
        assert (
            await uow.session.scalar(
                select(PaymentOperation).where(PaymentOperation.tranche_id == ids["tranches"][0])
            )
            is None
        )


async def test_hourly_multi_tranche_split_settles_only_when_all_confirm(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, tmp_path: Any, test_settings: Any
) -> None:
    ids = await hourly_booking(
        sessionmaker, frozen_clock, rate=60_000, payable_minutes=60, captures=[40_000, 40_000]
    )
    admin = await _admin(sessionmaker)
    settings = settings_for(test_settings, tmp_path)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_type="session",
        unit_id=ids["session"],
    )
    result = await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), admin, _decide_body())
    # Earned floor 60000; eligible = 80000 - 60000 = 20000; split 50/50.
    assert result["worker_allocation_paise"] == 70_000
    assert result["employer_allocation_paise"] == 10_000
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
        assert len(rows) == 2
        ops = list(
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id.in_(ids["tranches"]))
                )
            )
            .scalars()
            .all()
        )
        assert sorted((o.kind, o.requested_amount_paise) for o in ops) == [
            ("REFUND", 10_000),
            ("RELEASE", 30_000),
            ("RELEASE", 40_000),
        ]
    # Confirm only the base tranche leg first: dispute must NOT report settled.
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        base_ops = list(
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
    for operation in base_ops:
        await event(
            sessionmaker,
            settings,
            frozen_clock,
            kind="release.settled" if operation.kind == "RELEASE" else "refund.processed",
            operation_key=operation.operation_key,
            provider_reference=operation.provider_reference,
            amount_paise=operation.requested_amount_paise,
        )
    await publish(sessionmaker, settings, frozen_clock)
    dispute = await _dispute_row(sessionmaker, uuid.UUID(view["id"]))
    assert dispute.settlement_status == "PARTIALLY_SETTLED"
    await _confirm_all(sessionmaker, settings, frozen_clock)
    dispute = await _dispute_row(sessionmaker, uuid.UUID(view["id"]))
    assert dispute.settlement_status == "SETTLED"
    async with UnitOfWork(sessionmaker) as uow:
        session_row = await uow.session.raw.get_one(HourlySession, ids["session"])
        assert session_row.payment_state == "SETTLED"
        assert session_row.payment_settled_at is not None


async def test_complaint_decision_moves_no_money_but_applies_fault_honour(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        day_status="PAID",
        payment_state="SETTLED",
    )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        day.payment_settled_at = NOW - dt.timedelta(hours=2)
    admin = await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_id=ids["days"][0],
        kind="COMPLAINT",
    )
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
    assert result["worker_allocation_paise"] == 0
    assert await _scores(sessionmaker, ids["worker"], ids["employer"]) == (45, 52)
    async with UnitOfWork(sessionmaker) as uow:
        assert (
            await uow.session.scalar(
                select(PaymentOperation).where(PaymentOperation.tranche_id == ids["tranches"][0])
            )
            is None
        )
        tranche = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
        assert tranche.status == "FUNDED"


async def test_complaint_window_boundary_exactly_72h(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        day_status="PAID",
        payment_state="SETTLED",
    )
    settled_at = NOW - dt.timedelta(hours=72)
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        day.payment_settled_at = settled_at
    # At exactly settlement + 72h the window is closed (correction A).
    with pytest.raises(Conflict) as exc:
        await _raise(
            sessionmaker,
            frozen_clock,
            actor=ids["worker"],
            unit_id=ids["days"][0],
            kind="COMPLAINT",
        )
    assert exc.value.details["reason"] == "complaint_window_closed"
    # One second earlier it was open.
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        day.payment_settled_at = settled_at + dt.timedelta(seconds=1)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_id=ids["days"][0],
        kind="COMPLAINT",
    )
    assert view["status"] == "OPEN"


async def test_mixed_committed_and_uncommitted_complaint_coexists_with_financial(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock, capture=100_000)
    async with UnitOfWork(sessionmaker) as uow:
        # 30000 already committed (in flight) before any dispute.
        await settlement.reserve(
            uow.session,
            tranche_id=ids["tranches"][0],
            kind="RELEASE",
            amount_paise=30_000,
            occurrence="pre-dispute-partial-release",
            actor_id=ids["employer"],
            now=NOW,
        )
    financial = await _raise(
        sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0]
    )
    complaint = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_id=ids["days"][0],
        kind="COMPLAINT",
    )
    assert financial["kind"] == "FINANCIAL"
    assert complaint["kind"] == "COMPLAINT"
    async with UnitOfWork(sessionmaker) as uow:
        tranche = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
        assert tranche.status == "ON_HOLD_DISPUTE"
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
        assert len(ops) == 1 and ops[0].requested_amount_paise == 30_000


async def test_raise_rolls_back_on_outbox_failure(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, monkeypatch: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)

    async def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("outbox unavailable")

    monkeypatch.setattr(disputes, "_notify", boom)
    with pytest.raises(RuntimeError):
        await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    monkeypatch.undo()
    async with UnitOfWork(sessionmaker) as uow:
        assert await uow.session.scalar(select(Dispute.id)) is None
        tranche = await uow.session.raw.get_one(EscrowTranche, ids["tranches"][0])
        assert tranche.status == "FUNDED"
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.status == "SCHEDULED"


def _file_row(owner: uuid.UUID, label: str) -> File:
    digest = hashlib.sha256(label.encode()).hexdigest()
    return File(
        id=uuid.uuid4(),
        owner_user_id=owner,
        purpose="dispute_evidence",
        storage_key=f"final/{label}",
        content_type="image/png",
        size_bytes=10,
        sha256=digest,
        scanned_status="clean",
        scan_sha256=digest,
        is_private=True,
    )


async def test_evidence_cap_five_per_party_atomic_under_concurrency(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    files = [_file_row(ids["worker"], f"ev-{i}") for i in range(8)]
    async with UnitOfWork(sessions := sessionmaker) as uow:
        for row in files:
            uow.session.raw.add(row)

    async def attach(file_id: uuid.UUID) -> Any:
        try:
            async with UnitOfWork(sessions) as uow:
                return await disputes.attach_evidence(
                    uow.session,
                    dispute_id,
                    actor_id=ids["worker"],
                    file_id=file_id,
                    note="evidence",
                    now=frozen_clock.now(),
                    production=False,
                )
        except Conflict:
            return None

    results = await asyncio.gather(*(attach(f.id) for f in files))
    assert sum(r is not None for r in results) == 5
    async with UnitOfWork(sessions) as uow:
        from app.db.models.disputes import DisputeEvidence

        rows = list(
            (
                await uow.session.execute(
                    select(DisputeEvidence).where(DisputeEvidence.dispute_id == dispute_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 5


async def test_responded_at_records_first_counterparty_response_only(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])

    async def message(author: uuid.UUID, author_type: str, text: str) -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await disputes.add_message(
                uow.session,
                dispute_id,
                author_id=author,
                author_type=author_type,
                body=text,
                now=frozen_clock.now(),
            )

    await message(ids["worker"], "worker", "I worked the full day, here is my account.")
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.responded_at is None  # raiser messages never count
    await message(admin, "admin", "We are reviewing the records now.")
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.responded_at is None  # admin messages never count
    frozen_clock.set(NOW + dt.timedelta(hours=3))
    await message(ids["employer"], "employer", "The worker left at lunch time.")
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.responded_at == NOW + dt.timedelta(hours=3)
    frozen_clock.set(NOW + dt.timedelta(hours=5))
    await message(ids["employer"], "employer", "Adding one more detail.")
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.responded_at == NOW + dt.timedelta(hours=3)


async def test_no_deadline_extension_on_recovery(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        finished_at = day.work_finished_at
        assert finished_at is not None
        finished = finished_at
        from app.modules.scheduler import service as scheduler

        await scheduler.schedule(
            uow.session,
            action_type="AUTO_APPROVE",
            entity_type="work_unit",
            entity_id=ids["days"][0],
            run_at=finished + dt.timedelta(hours=24),
        )
    # Dispute raised during the review window, decided after the original
    # 24h approval deadline has passed (F recovery: no fresh 24h).
    frozen_clock.set(finished + dt.timedelta(hours=1))
    view = await _raise(sessionmaker, frozen_clock, actor=ids["employer"], unit_id=ids["days"][0])
    admin = await _admin(sessionmaker)
    frozen_clock.set(finished + dt.timedelta(hours=30))
    await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_WORKER", split_worker_pct=None),
    )
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.status == "WORK_FINISHED"  # restored exactly, not auto-approved
        auto = await uow.session.scalar(
            select(ScheduledAction).where(
                ScheduledAction.action_type == "AUTO_APPROVE",
                ScheduledAction.entity_id == ids["days"][0],
                ScheduledAction.status == "pending",
            )
        )
        assert auto is not None
        assert auto.generation == 2
        assert auto.run_at == finished + dt.timedelta(hours=24)


async def test_immutable_decision_and_append_only_tables(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_database_url: str
) -> None:
    from tests.integration.test_honour_merge_gate import _runtime_engine

    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    await _decide(sessionmaker, frozen_clock, dispute_id, admin, _decide_body())
    # Even the owner cannot rewrite finalized decision facts (trigger) ...
    with pytest.raises(DBAPIError):
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(
                text("UPDATE disputes SET decision_note = 'rewritten' WHERE id = :id"),
                {"id": str(dispute_id)},
            )
    # ... and the restricted runtime role cannot mutate append-only tables.
    owner_engine, runtime_engine, _password = await _runtime_engine(test_database_url)
    try:
        async with runtime_engine.begin() as conn:
            with pytest.raises(DBAPIError):
                await conn.execute(
                    text(
                        "UPDATE dispute_allocations SET worker_new_paise = 0 WHERE dispute_id = :id"
                    ),
                    {"id": str(dispute_id)},
                )
        async with runtime_engine.begin() as conn:
            with pytest.raises(DBAPIError):
                await conn.execute(
                    text("DELETE FROM disputes WHERE id = :id"), {"id": str(dispute_id)}
                )
        async with runtime_engine.begin() as conn:
            with pytest.raises(DBAPIError):
                await conn.execute(text("TRUNCATE disputes"))
    finally:
        await runtime_engine.dispose()
        await owner_engine.dispose()
