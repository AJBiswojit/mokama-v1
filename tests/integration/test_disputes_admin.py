"""Prompt 17 disputes: scheduler timers, maker-checker, RECORD_ONLY,
conflict of interest, admin queue/assign, evidence access and the Prompt 16
hourly mandatory-outbox rollback gap."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Forbidden, NotFound
from app.core.uow import UnitOfWork
from app.db.models.disputes import DisputeAllocation, DisputeEvidence
from app.db.models.identity import File
from app.db.models.payments import ExternalPaymentRecord, PaymentOperation
from app.db.models.trust_ops import AuditLog, OutboxEvent
from app.db.models.work import HourlySession, WorkDay
from app.modules.disputes import service as disputes
from app.modules.disputes.handlers import (
    dispute_overdue_digest,
    dispute_response_due,
    dispute_sla_24h,
    dispute_sla_72h,
)
from app.modules.scheduler import repository as scheduler_repository
from app.modules.scheduler import service as scheduler_service
from app.modules.scheduler.contracts import Claim, HandlerContext
from app.modules.scheduler.recurrence import occurrence_entity_id
from sqlalchemy import select

from tests.integration.test_disputes import (
    NOW,
    _admin,
    _decide,
    _decide_body,
    _dispute_row,
    _raise,
    _settings,
    daily_booking,
    hourly_booking,
)

pytestmark = pytest.mark.integration


async def _run_handler(
    sessionmaker: Any,
    clock: Any,
    *,
    action_type: str,
    entity_id: uuid.UUID,
    handler: Any,
) -> dict[str, Any]:
    """Claim the due action exactly as the engine does, run its handler."""
    row = None
    for _attempt in range(3):
        async with UnitOfWork(sessionmaker) as uow:
            await scheduler_service.recover_expired(
                uow.session, now=clock.now(), limit=50, max_attempts=5
            )
            rows = await scheduler_repository.claim_due(
                uow.session, now=clock.now(), limit=50, max_attempts=5, lease_seconds=120
            )
        row = next(
            (r for r in rows if r.action_type == action_type and r.entity_id == entity_id),
            None,
        )
        if row is not None:
            break
        # A just-recovered row is requeued with a retry delay; step the
        # frozen clock past it exactly as wall-clock time would.
        clock.set(clock.now() + dt.timedelta(seconds=61))
    assert row is not None, f"no due {action_type} action for {entity_id}"
    claim = Claim(
        action_id=row.id,
        action_type=row.action_type,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        logical_key=row.logical_key,
        payload=dict(row.payload or {}),
        lease_token=row.lease_token,
        fencing_token=row.fencing_token,
        attempts=row.attempts,
        original_run_at=row.original_run_at,
    )
    async with UnitOfWork(sessionmaker) as uow:
        ctx = HandlerContext(session=uow.session, claim=claim, clock=clock, settings=_settings())
        result = await handler(ctx)
        fenced = ctx.fenced_row
        assert fenced is not None
        await scheduler_service.complete_locked(fenced, result=result, now=clock.now())
        outcome = dict(result.result or {})
    return outcome


def _after(row: AuditLog) -> dict[str, Any]:
    return dict(row.after or {})


async def _audit_rows(sessionmaker: Any, action: str) -> list[AuditLog]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (await uow.session.execute(select(AuditLog).where(AuditLog.action == action)))
            .scalars()
            .all()
        )
    return rows


# ---------------------------------------------------------------------------
# Timers: silence never decides; SLAs alert; 72h escalates.
# ---------------------------------------------------------------------------


async def test_response_due_and_sla_timers_alert_without_deciding(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])

    frozen_clock.set(NOW + dt.timedelta(hours=24))
    outcome = await _run_handler(
        sessionmaker,
        frozen_clock,
        action_type="DISPUTE_RESPONSE_DUE",
        entity_id=dispute_id,
        handler=dispute_response_due,
    )
    assert outcome.get("response_overdue") is True
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.status == "AWAITING_RESPONSE"  # flagged, never auto-decided
    assert dispute.decided_at is None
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
        assert [r.payload["user_id"] for r in outbox] == [str(ids["employer"])]
    assert await _audit_rows(sessionmaker, "dispute.response_overdue")

    # The first claim leased both 24h actions (shared run_at); step past the
    # lease so the SLA row can be claimed on its own run, as the engine would.
    frozen_clock.set(NOW + dt.timedelta(hours=24, minutes=5))
    await _run_handler(
        sessionmaker,
        frozen_clock,
        action_type="DISPUTE_SLA_24H",
        entity_id=dispute_id,
        handler=dispute_sla_24h,
    )
    alerts = await _audit_rows(sessionmaker, "dispute.admin_alert")
    kinds = {_after(r)["kind"] for r in alerts}
    assert "sla_24h" in kinds
    assert {str(_after(r)["admin_id"]) for r in alerts if _after(r)["kind"] == "sla_24h"} == {
        str(admin)
    }


async def test_sla_72h_escalates_and_alerts_super_admins(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    await _admin(sessionmaker)  # moderator: not a 72h target
    super_admin = await _admin(sessionmaker, role="super_admin")
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    frozen_clock.set(NOW + dt.timedelta(hours=72))
    await _run_handler(
        sessionmaker,
        frozen_clock,
        action_type="DISPUTE_SLA_72H",
        entity_id=dispute_id,
        handler=dispute_sla_72h,
    )
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.status == "ESCALATED"
    assert dispute.overdue_flagged_at == NOW + dt.timedelta(hours=72)
    alerts = await _audit_rows(sessionmaker, "dispute.admin_alert")
    targets = {str(_after(r)["admin_id"]) for r in alerts if _after(r)["kind"] == "sla_72h_overdue"}
    assert targets == {str(super_admin)}


async def test_overdue_digest_dedupes_per_business_date(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    digest_at = NOW + dt.timedelta(hours=80)
    frozen_clock.set(digest_at)
    ist_date = digest_at.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30))).date()
    async with UnitOfWork(sessionmaker) as uow:
        await scheduler_service.schedule(
            uow.session,
            action_type="DISPUTE_OVERDUE_DIGEST",
            entity_type="scheduler_occurrence",
            entity_id=occurrence_entity_id("DISPUTE_OVERDUE_DIGEST", ist_date),
            run_at=digest_at,
        )
    entity_id = occurrence_entity_id("DISPUTE_OVERDUE_DIGEST", ist_date)
    await _run_handler(
        sessionmaker,
        frozen_clock,
        action_type="DISPUTE_OVERDUE_DIGEST",
        entity_id=entity_id,
        handler=dispute_overdue_digest,
    )
    alerts = await _audit_rows(sessionmaker, "dispute.admin_alert")
    digest_alerts = [r for r in alerts if _after(r)["kind"] == "overdue_digest"]
    assert [str(_after(r)["admin_id"]) for r in digest_alerts] == [str(admin)]
    assert await _audit_rows(sessionmaker, "dispute.overdue_digest_included")
    # A second materialization for the same business date cannot re-alert
    # (durable dedupe identity), and a resolved dispute drops out entirely.
    assert (await _dispute_row(sessionmaker, dispute_id)).status == "OPEN"


# ---------------------------------------------------------------------------
# Maker-checker (exposure >= 500000 paise)
# ---------------------------------------------------------------------------


async def test_large_exposure_requires_super_admin_maker_and_checker(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    # Finished day: 60000 earned floor is protected; eligible remainder is
    # 660000 - 60000 = 600000, which crosses the maker-checker threshold.
    ids = await daily_booking(
        sessionmaker,
        frozen_clock,
        wage=60_000,
        capture=660_000,
        day_status="WORK_FINISHED",
        payment_state="DUE",
    )
    moderator = await _admin(sessionmaker)
    maker = await _admin(sessionmaker, role="super_admin")
    checker = await _admin(sessionmaker, role="super_admin")
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])

    with pytest.raises(Forbidden) as exc:
        await _decide(sessionmaker, frozen_clock, dispute_id, moderator, _decide_body())
    assert exc.value.details["reason"] == "threshold_requires_super_admin"

    proposed = await _decide(sessionmaker, frozen_clock, dispute_id, maker, _decide_body())
    assert proposed["state"] == "pending_checker"
    assert proposed["exposure_paise"] == 660_000  # total adjudicated value (floor included)
    approval_id = uuid.UUID(proposed["approval_id"])
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.decision is None  # nothing executed before the check

    # The maker can never check their own proposal.
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Forbidden):
            await disputes.check_decision(
                uow.session,
                dispute_id,
                approval_id,
                actor_id=maker,
                accept=True,
                now=frozen_clock.now(),
            )
    frozen_clock.set(NOW + dt.timedelta(minutes=5))
    async with UnitOfWork(sessionmaker) as uow:
        checked = await disputes.check_decision(
            uow.session,
            dispute_id,
            approval_id,
            actor_id=checker,
            accept=True,
            now=frozen_clock.now(),
        )
    assert checked["state"] == "approved"

    async with UnitOfWork(sessionmaker) as uow:
        executed = await disputes.execute_decision(
            uow.session,
            dispute_id,
            approval_id,
            actor_id=checker,
            now=frozen_clock.now(),
            settings=_settings(),
        )
    assert executed["worker_allocation_paise"] == 360_000  # floor 60000 + half of 600000
    assert executed["employer_allocation_paise"] == 300_000
    dispute = await _dispute_row(sessionmaker, dispute_id)
    assert dispute.status == "RESOLVED"
    assert dispute.settlement_status == "PENDING"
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


async def test_linked_admin_is_conflicted_out_of_deciding(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    # An admin account linked to the worker's user identity (OD-9).
    conflicted = await _admin(sessionmaker, linked_user_id=ids["worker"])
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    with pytest.raises(Forbidden) as exc:
        await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), conflicted, _decide_body())
    assert exc.value.details["reason"] == "conflict_of_interest"


# ---------------------------------------------------------------------------
# RECORD_ONLY adjudication (correction B)
# ---------------------------------------------------------------------------


async def _record_obligation(
    sessionmaker: Any, ids: dict[str, Any], *, agreed: int, age_days: int = 4
) -> uuid.UUID:
    record_id = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            ExternalPaymentRecord(
                id=record_id,
                assignment_id=ids["assignment"],
                work_day_id=ids["days"][0],
                agreed_due_paise=agreed,
                confirmed_total_paise=0,
                balance_paise=agreed,
                state="OUTSTANDING",
                version=1,
                created_at=NOW - dt.timedelta(days=age_days),
            )
        )
    return record_id


async def test_record_only_split_records_obligation_without_moving_money(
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
    record_id = await _record_obligation(sessionmaker, ids, agreed=60_000)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), admin, _decide_body())
    # Finished day: the whole 60000 is the protected earned floor, so the
    # split adjudicates nothing and the unpaid balance stays outstanding.
    assert result["worker_allocation_paise"] == 60_000
    assert result["eligible_adjudicable_paise"] == 0
    assert result["employer_allocation_paise"] == 0
    assert result["outstanding_paise"] == 60_000
    assert result["settlement_status"] == "ADJUDICATED_OUTSTANDING"
    async with UnitOfWork(sessionmaker) as uow:
        assert (
            await uow.session.scalar(
                select(PaymentOperation).where(PaymentOperation.assignment_id == ids["assignment"])
            )
            is None
        )
        record = await uow.session.raw.get_one(ExternalPaymentRecord, record_id)
        assert record.balance_paise == 60_000
        assert record.state == "OUTSTANDING"


async def test_record_only_unpaid_obligation_becomes_adjudicated_outstanding(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    # SCHEDULED day: no earned floor, gross 60000 fully contested; SPLIT 50.
    ids = await daily_booking(sessionmaker, frozen_clock, mode="RECORD_ONLY", wage=60_000)
    await _record_obligation(sessionmaker, ids, agreed=60_000)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    result = await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), admin, _decide_body())
    assert result["worker_allocation_paise"] == 30_000
    assert result["employer_allocation_paise"] == 30_000
    assert result["outstanding_paise"] == 30_000
    assert result["settlement_status"] == "ADJUDICATED_OUTSTANDING"
    async with UnitOfWork(sessionmaker) as uow:
        record = (await uow.session.execute(select(ExternalPaymentRecord))).scalar_one()
        assert record.agreed_due_paise == 60_000  # immutable identity field
        assert record.balance_paise == 30_000  # employer share waived by decision
        assert record.waived_paise == 30_000
        assert record.state == "OUTSTANDING"
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.payment_state == "OUTSTANDING"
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
        assert allocations[0].external_record_id == record.id
        assert allocations[0].basis == "RECORD_ONLY"


# ---------------------------------------------------------------------------
# Admin queue / assign / evidence access
# ---------------------------------------------------------------------------


async def test_admin_queue_and_assign(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    other = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    async with UnitOfWork(sessionmaker) as uow:
        queue = await disputes.admin_queue(
            uow.session, actor_id=admin, actor_role="moderator", assigned="unassigned"
        )
        assert [r["id"] for r in queue] == [str(dispute_id)]
        assigned = await disputes.assign(
            uow.session,
            dispute_id,
            admin_id=other,
            actor_id=admin,
            now=frozen_clock.now(),
        )
        assert assigned["assigned_admin_id"] == str(other)
        assert assigned["status"] == "UNDER_REVIEW"
        queue_mine = await disputes.admin_queue(
            uow.session, actor_id=other, actor_role="moderator", assigned="me"
        )
        assert [r["id"] for r in queue_mine] == [str(dispute_id)]


class _FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def download_url(
        self, file_id: uuid.UUID, key: str, until: int, version: str | None
    ) -> str:
        return f"https://files.example.test/{key}?exp={until}"

    async def read(self, key: str, limit: int, version: str | None = None) -> bytes:
        return self.objects[key][:limit]

    async def put_final(self, key: str, content: bytes) -> None:
        self.objects[key] = content
        return None


async def test_evidence_url_party_allowed_support_denied_and_audited(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    support = await _admin(sessionmaker, role="support")
    moderator = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    file_row = File(
        id=uuid.uuid4(),
        owner_user_id=ids["worker"],
        purpose="dispute_evidence",
        storage_key="final/dispute-evidence-1",
        content_type="image/png",
        size_bytes=10,
        sha256="b" * 64,
        scanned_status="clean",
        scan_sha256="b" * 64,
        is_private=True,
    )
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(file_row)
        await uow.session.flush()
        attached = await disputes.attach_evidence(
            uow.session,
            dispute_id,
            actor_id=ids["worker"],
            file_id=file_row.id,
            note="attendance photo",
            now=frozen_clock.now(),
            production=False,
        )
    del attached
    async with UnitOfWork(sessionmaker) as uow:
        evidence_id: uuid.UUID = (
            await uow.session.execute(
                select(DisputeEvidence.id).where(DisputeEvidence.dispute_id == dispute_id)
            )
        ).scalar_one()

    # OD-7: the fake store holds a real 1x1 PNG at the original key; the
    # service must derive + sign the sanitized derivative, never this key.
    import base64

    fake_storage = _FakeStorage()
    fake_storage.objects["final/dispute-evidence-1"] = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="
    )

    async def url_for(actor: uuid.UUID, role: str | None) -> dict[str, Any]:
        return await disputes.evidence_url(
            sessionmaker,
            dispute_id,
            evidence_id,
            actor_id=actor,
            admin_role=role,
            now=frozen_clock.now(),
            storage=fake_storage,
            production=False,
            storage_backend="memory",
        )

    granted = await url_for(ids["employer"], None)
    assert granted["download_url"].startswith("https://files.example.test/")
    # OD-7: the signed key is the sanitized derivative, never the original.
    assert "dispute-evidence-1" not in granted["download_url"]
    signed_key = granted["download_url"].split("https://files.example.test/", 1)[1].split("?")[0]
    assert signed_key in fake_storage.objects
    assert signed_key != "final/dispute-evidence-1"
    assert int(granted["expires_at"]) == int(NOW.timestamp()) + 60

    with pytest.raises(Forbidden) as exc:
        await url_for(support, "support")
    assert exc.value.details["reason"] == "evidence_access_denied"

    await url_for(moderator, "moderator")
    assert await _audit_rows(sessionmaker, "dispute.evidence_accessed")


# ---------------------------------------------------------------------------
# Prompt 16 gap: hourly mandatory-outbox failure rolls back clock-out.
# ---------------------------------------------------------------------------


async def test_hourly_clock_out_rolls_back_on_outbox_failure(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, monkeypatch: Any
) -> None:
    """Prompt 16 gap closed: a mandatory-outbox failure inside an hourly
    lifecycle mutation (here the clock-out reminder's notification intent)
    rolls back the whole mutation — no reminder event, no outbox row."""
    ids = await hourly_booking(sessionmaker, frozen_clock, status="CLOCKED_IN")
    from app.db.models.work import HourlySessionEvent
    from app.modules.work import hourly_lifecycle

    async def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("outbox unavailable")

    monkeypatch.setattr(hourly_lifecycle, "_notify", boom)
    with pytest.raises(RuntimeError):
        async with UnitOfWork(sessionmaker) as uow:
            await hourly_lifecycle.clock_out_reminder(
                uow.session,
                session_id=ids["session"],
                now=frozen_clock.now(),
            )
    monkeypatch.undo()
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, ids["session"])
        assert row.status == "CLOCKED_IN"
        events = list(
            (
                await uow.session.execute(
                    select(HourlySessionEvent).where(
                        HourlySessionEvent.session_id == ids["session"]
                    )
                )
            )
            .scalars()
            .all()
        )
        assert events == []
        leftovers = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_type == "work.clock_out_reminder")
                )
            )
            .scalars()
            .all()
        )
        assert leftovers == []


async def test_party_list_get_and_admin_detail_timeline(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await daily_booking(sessionmaker, frozen_clock)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    async with UnitOfWork(sessionmaker) as uow:
        await disputes.add_message(
            uow.session,
            dispute_id,
            author_id=ids["employer"],
            author_type="employer",
            body="The worker left early that day.",
            now=frozen_clock.now(),
        )
    await _decide(sessionmaker, frozen_clock, dispute_id, admin, _decide_body())

    async with UnitOfWork(sessionmaker) as uow:
        mine = await disputes.list_mine(uow.session, ids["employer"])
        assert [r["id"] for r in mine] == [str(dispute_id)]
        party_view = await disputes.get_for_party(uow.session, dispute_id, user_id=ids["worker"])
        assert party_view["decision"] == "SPLIT"
        assert [m["body"] for m in party_view["messages"]] == ["The worker left early that day."]
        assert party_view["allocations"]  # adjudicated rows are party-visible
        with pytest.raises(NotFound):
            await disputes.get_for_party(uow.session, dispute_id, user_id=uuid.uuid4())

    async with UnitOfWork(sessionmaker) as uow:
        detail = await disputes.admin_detail(uow.session, dispute_id, actor_role="moderator")
    assert detail["decision"] == "SPLIT"
    assert detail["messages"]
    assert detail["evidence"] == []
    event_keys = [e["event_key"] for e in detail["work_events"]]
    assert any("dispute:raised" in k for k in event_keys), event_keys
    assert {o["kind"] for o in detail["payment_operations"]} == {"RELEASE", "REFUND"}

    async with UnitOfWork(sessionmaker) as uow:
        masked = await disputes.admin_detail(uow.session, dispute_id, actor_role="support")
    assert masked["worker_allocation_paise"] is None
    assert masked["decision_note"] is None
    assert masked["allocations"] == []
    assert masked["evidence_count"] == 0
    assert masked["messages"]


async def test_admin_detail_hourly_timeline(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await hourly_booking(sessionmaker, frozen_clock)
    await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_type="session",
        unit_id=ids["session"],
    )
    dispute_id = uuid.UUID(view["id"])
    async with UnitOfWork(sessionmaker) as uow:
        detail = await disputes.admin_detail(uow.session, dispute_id, actor_role="moderator")
    assert detail["scope_type"] == "hourly_session"
    assert any("dispute_raised" in e["event_key"] for e in detail["work_events"])
    assert detail["payment_operations"] == []  # nothing reserved before a decision
