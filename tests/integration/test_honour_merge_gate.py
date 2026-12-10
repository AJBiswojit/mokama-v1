"""Prompt 08 merge-gate evidence: focused verification for the final review.

Only evidence the Prompt 08 build did not already establish lives here; the
existing unit, engine and API suites are reused unchanged. Everything runs
against the real PostgreSQL test database (and real Redis where the Prompt 07
outbox publisher is involved).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import secrets
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import redis.asyncio as redis_asyncio
import sqlalchemy as sa
from app.core.errors import Conflict, Forbidden, ValidationFailed
from app.core.uow import UnitOfWork
from app.db.models.enums import HonourEventType, UserRole
from app.db.models.identity import AdminUser
from app.db.models.trust_ops import AuditLog, HonourAppeal, Notification, OutboxEvent
from app.modules.honour import repository as honour_repo
from app.modules.honour import service as honour_service
from app.modules.honour import verify as honour_verify
from app.modules.honour.events import build_event_key
from app.modules.honour.service import AdminActor
from app.workers.outbox_publisher import OutboxPublisher
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.test_honour_engine import (
    DEFAULTS,
    NOW,
    add_admin,
    add_assignment,
    add_dispute,
    add_request,
    add_user,
    add_workday,
    apply,
    event_rows,
    outbox_keys,
    profile_row,
)

pytestmark = pytest.mark.asyncio

RECORD_PAYMENT = {
    "payment_confirmed": True,
    "payment_mode": "RECORD_ONLY",
    "completed_at": NOW.isoformat(),
    "external_payment_confirmed": True,
}


async def _booking(
    sessionmaker: Any,
    *,
    worker: uuid.UUID,
    employer: uuid.UUID,
    payment_mode: str = "RECORD_ONLY",
) -> SimpleNamespace:
    """One authoritative job → request → assignment → work day chain."""
    ids = SimpleNamespace(
        job=uuid.uuid4(), request=uuid.uuid4(), assignment=uuid.uuid4(), day=uuid.uuid4()
    )
    sent = NOW - dt.timedelta(minutes=10)
    await add_request(
        sessionmaker,
        request_id=ids.request,
        job_id=ids.job,
        worker_id=worker,
        employer_id=employer,
        sent_at=sent,
        status="ACCEPTED",
    )
    await add_assignment(
        sessionmaker,
        assignment_id=ids.assignment,
        job_id=ids.job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=sent + dt.timedelta(minutes=1),
        payment_mode=payment_mode,
    )
    await add_workday(
        sessionmaker,
        day_id=ids.day,
        assignment_id=ids.assignment,
        job_id=ids.job,
        start=NOW - dt.timedelta(hours=5),
        end=NOW + dt.timedelta(hours=3),
    )
    return ids


async def _add_admin_row(
    sessionmaker: Any,
    admin_id: uuid.UUID,
    *,
    role: str = "super_admin",
    linked_user_id: uuid.UUID | None = None,
) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            AdminUser(
                id=admin_id,
                email=f"{admin_id}@example.test",
                full_name="Merge Gate Admin",
                role=role,
                password_hash="x" * 60,
                totp_enabled=True,
                review_identity_attested=True,
                linked_user_id=linked_user_id,
                status="active",
            )
        )


# ---------------------------------------------------------------------------
# D-08-03 — approved resolution: role-scoped identities and counters
# ---------------------------------------------------------------------------


async def test_d0803_distinct_identities_counters_and_employer_zero_weight(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """One completed-and-paid assignment scores each role exactly once.

    worker: completed_work +5 with one worker jobs-completed increment;
    employer: completed_work requested 0 — counter increment only, no score
    change and no ordinary score-change notification. Replays never duplicate.
    """
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    evidence = {"assignment_id": str(ids.assignment), **RECORD_PAYMENT}
    reason = "merge gate completion"

    worker_event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason=reason,
        settings=DEFAULTS,
        now=NOW,
        evidence=evidence,
    )
    employer_event = await apply(
        sessionmaker,
        user_id=employer,
        role="employer",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason=reason,
        settings=DEFAULTS,
        now=NOW,
        evidence=evidence,
    )
    # Distinct durable role-scoped identities for the same domain object.
    assert worker_event.idempotency_key == build_event_key(
        "completed_work", "assignment", str(ids.assignment), worker, "worker"
    )
    assert employer_event.idempotency_key == build_event_key(
        "completed_work", "assignment", str(ids.assignment), employer, "employer"
    )
    assert worker_event.idempotency_key != employer_event.idempotency_key
    assert worker_event.duplicate is False and employer_event.duplicate is False

    assert (worker_event.requested_delta, worker_event.effective_delta) == (5, 5)
    assert (employer_event.requested_delta, employer_event.effective_delta) == (0, 0)
    worker_profile = await profile_row(sessionmaker, worker, "worker")
    employer_profile = await profile_row(sessionmaker, employer, "employer")
    assert (
        int(worker_profile.honour_score),
        worker_profile.jobs_completed,
        worker_profile.no_shows,
    ) == (55, 1, 0)
    assert (
        int(employer_profile.honour_score),
        employer_profile.jobs_completed,
        employer_profile.jobs_posted,
        employer_profile.late_fundings,
    ) == (50, 1, 0, 0)

    worker_rows = [r for r in await event_rows(sessionmaker, worker) if r.role == "worker"]
    employer_rows = [r for r in await event_rows(sessionmaker, employer) if r.role == "employer"]
    assert [(int(r.delta), int(r.effective_delta)) for r in worker_rows] == [(5, 5)]
    assert [(int(r.delta), int(r.effective_delta)) for r in employer_rows] == [(0, 0)]
    assert employer_rows[0].actor_type == "system"
    # The zero-effective employer event is recorded but emits no score-change
    # notification intent.
    keys = await outbox_keys(sessionmaker)
    assert keys == [f"honour.score_changed:{worker_event.idempotency_key}"]

    # Repeated processing never duplicates counters or events.
    worker_replay = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason=reason,
        settings=DEFAULTS,
        now=NOW,
        evidence=evidence,
    )
    employer_replay = await apply(
        sessionmaker,
        user_id=employer,
        role="employer",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason=reason,
        settings=DEFAULTS,
        now=NOW,
        evidence=evidence,
    )
    assert worker_replay.duplicate is True and employer_replay.duplicate is True
    worker_profile = await profile_row(sessionmaker, worker, "worker")
    employer_profile = await profile_row(sessionmaker, employer, "employer")
    assert (worker_profile.jobs_completed, int(worker_profile.honour_score)) == (1, 55)
    assert (employer_profile.jobs_completed, int(employer_profile.honour_score)) == (1, 50)
    assert len(await event_rows(sessionmaker, worker)) == 1
    assert len(await event_rows(sessionmaker, employer)) == 1
    expected_key = f"honour.score_changed:{worker_event.idempotency_key}"
    assert await outbox_keys(sessionmaker) == [expected_key]


async def test_d0803_outer_failure_rolls_back_score_counters_events_outbox(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """A caller-side failure around the D-08-03 mutations persists nothing."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    evidence = {"assignment_id": str(ids.assignment), **RECORD_PAYMENT}

    with pytest.raises(RuntimeError):
        async with UnitOfWork(sessionmaker) as uow:
            for user_id, role in ((worker, "worker"), (employer, "employer")):
                await honour_service.apply_event(
                    uow.session,
                    user_id=user_id,
                    role=UserRole(role),
                    event_type=HonourEventType.COMPLETED_WORK,
                    scope_type="assignment",
                    scope_id=str(ids.assignment),
                    reason="rollback proof",
                    actor_type="system",
                    actor_id=None,
                    now=NOW,
                    settings=DEFAULTS,
                    evidence=evidence,
                )
            raise RuntimeError("outer failure")

    for user_id, role in ((worker, "worker"), (employer, "employer")):
        assert [r for r in await event_rows(sessionmaker, user_id) if r.role == role] == []
        profile = await profile_row(sessionmaker, user_id, role)
        assert int(profile.honour_score) == 50 and profile.jobs_completed == 0
    assert await outbox_keys(sessionmaker) == []


# ---------------------------------------------------------------------------
# Fairness / eligibility: evidence gaps in the existing suite
# ---------------------------------------------------------------------------


async def test_silent_review_penalty_contract(sessionmaker: Any, truncate_tables: None) -> None:
    """employer_silent_review is a real adverse type with strict evidence."""
    user_id, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, user_id, roles=("employer",))
    await add_user(sessionmaker, employer, roles=("worker",))
    ids = await _booking(sessionmaker, worker=employer, employer=user_id)
    with pytest.raises(ValidationFailed) as denied:
        await apply(
            sessionmaker,
            user_id=user_id,
            role="employer",
            event_type=HonourEventType.EMPLOYER_SILENT_REVIEW,
            scope_type="work_day",
            scope_id=str(ids.day),
            reason="silent review",
            settings=DEFAULTS,
            now=NOW,
            evidence={"work_day_id": str(ids.day)},
        )
    assert denied.value.details == {"reason": "invalid_evidence"}
    event = await apply(
        sessionmaker,
        user_id=user_id,
        role="employer",
        event_type=HonourEventType.EMPLOYER_SILENT_REVIEW,
        scope_type="work_day",
        scope_id=str(ids.day),
        reason="silent review",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "work_day_id": str(ids.day),
            "review_window_expired": True,
            "auto_approved": True,
        },
    )
    assert (event.requested_delta, event.effective_delta) == (-1, -1)
    profile = await profile_row(sessionmaker, user_id, "employer")
    assert int(profile.honour_score) == 49
    assert profile.jobs_completed == 0 and profile.late_fundings == 0


async def test_adverse_penalty_stops_at_zero_boundary(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """An adverse event near zero stops at the 0 bound and never goes negative."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",), score=5)
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_NO_SHOW,
        scope_type="work_day",
        scope_id=str(ids.day),
        reason="no show",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "work_day_id": str(ids.day),
            "no_fault_exception": False,
            "arrival_recorded": False,
        },
    )
    assert (event.requested_delta, event.effective_delta) == (-8, -5)
    assert int((await profile_row(sessionmaker, worker, "worker")).honour_score) == 0


async def test_completed_work_payment_confirmation_gates(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Completed work alone is never sufficient for a score reward."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer, payment_mode="ESCROW")
    base = {"assignment_id": str(ids.assignment)}
    with pytest.raises(ValidationFailed) as denied:
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.COMPLETED_WORK,
            scope_type="assignment",
            scope_id=str(ids.assignment),
            reason="completion",
            settings=DEFAULTS,
            now=NOW,
            evidence={
                **base,
                "completed_at": NOW.isoformat(),
                "payment_confirmed": False,
                "payment_mode": "ESCROW",
            },
        )
    assert denied.value.details == {"reason": "payment_not_confirmed"}
    with pytest.raises(ValidationFailed) as denied:
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.COMPLETED_WORK,
            scope_type="assignment",
            scope_id=str(ids.assignment),
            reason="completion",
            settings=DEFAULTS,
            now=NOW,
            evidence={
                **base,
                "completed_at": NOW.isoformat(),
                "payment_confirmed": True,
                "payment_mode": "ESCROW",
            },
        )
    assert denied.value.details == {"reason": "payment_reference_required"}


async def test_fast_accept_payment_mode_gates(sessionmaker: Any, truncate_tables: None) -> None:
    """ESCROW mode enforces its funding prerequisite; RECORD_ONLY inherits no
    escrow funding obligation and may not be forced into one."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    escrow = await _booking(sessionmaker, worker=worker, employer=employer, payment_mode="ESCROW")
    with pytest.raises(ValidationFailed) as denied:
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.FAST_ACCEPT,
            scope_type="assignment",
            scope_id=str(escrow.assignment),
            reason="fast accept",
            settings=DEFAULTS,
            now=NOW,
            evidence={
                "assignment_id": str(escrow.assignment),
                "request_id": str(escrow.request),
                "booking_confirmed": True,
                "payment_mode": "ESCROW",
            },
        )
    assert denied.value.details == {"reason": "funding_not_confirmed"}
    record_only = await _booking(sessionmaker, worker=worker, employer=employer)
    with pytest.raises(ValidationFailed) as denied:
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.FAST_ACCEPT,
            scope_type="assignment",
            scope_id=str(record_only.assignment),
            reason="fast accept",
            settings=DEFAULTS,
            now=NOW,
            evidence={
                "assignment_id": str(record_only.assignment),
                "request_id": str(record_only.request),
                "booking_confirmed": True,
                "payment_mode": "RECORD_ONLY",
                "funding_confirmed": True,
                "payment_reference": "escrow-ref-1",
            },
        )
    assert denied.value.details == {"reason": "funding_not_applicable"}


async def test_worker_cancel_requires_accepted_obligation(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Cancelling before acceptance creates no accepted obligation to cancel."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    with pytest.raises(ValidationFailed) as denied:
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.WORKER_CANCEL,
            scope_type="assignment",
            scope_id=str(ids.assignment),
            reason="cancel",
            settings=DEFAULTS,
            now=NOW,
            evidence={
                "assignment_id": str(ids.assignment),
                "cancelled_at": (NOW - dt.timedelta(hours=12)).isoformat(),
            },
        )
    assert denied.value.details == {"reason": "cancel_before_acceptance"}


async def test_split_outcome_alone_never_establishes_dispute_fault(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """A payout split/neutral decision can never be scored as a win or loss."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    dispute_id = uuid.uuid4()
    await add_dispute(
        sessionmaker,
        dispute_id=dispute_id,
        job_id=ids.job,
        raised_by=worker,
        against_user_id=employer,
        decision="SPLIT",
    )
    for event_type, fault in (
        (HonourEventType.DISPUTE_LOST, worker),
        (HonourEventType.DISPUTE_WON, employer),
    ):
        with pytest.raises(ValidationFailed) as denied:
            await apply(
                sessionmaker,
                user_id=worker,
                role="worker",
                event_type=event_type,
                scope_type="dispute",
                scope_id=str(dispute_id),
                reason="split outcome claim",
                settings=DEFAULTS,
                now=NOW,
                evidence={"dispute_id": str(dispute_id), "fault_attributed_to": str(fault)},
            )
        assert denied.value.details == {"reason": "dispute_outcome_mismatch"}
    event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.DISPUTE_NEUTRAL,
        scope_type="dispute",
        scope_id=str(dispute_id),
        reason="split outcome",
        settings=DEFAULTS,
        now=NOW,
        evidence={"dispute_id": str(dispute_id), "outcome": "SPLIT"},
    )
    assert (event.requested_delta, event.effective_delta) == (0, 0)


# ---------------------------------------------------------------------------
# Concurrency, durable identity and transaction ownership
# ---------------------------------------------------------------------------


async def test_concurrent_distinct_events_keep_contiguous_chain(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Concurrent events on one chain sequence contiguously with exact
    score_before chaining and boundary-correct arithmetic."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",), score=48)
    await add_user(sessionmaker, employer, roles=("employer",))
    first = await _booking(sessionmaker, worker=worker, employer=employer)
    second = await _booking(sessionmaker, worker=worker, employer=employer)

    async def fire(ids: SimpleNamespace, reason: str) -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.apply_event(
                uow.session,
                user_id=worker,
                role=UserRole("worker"),
                event_type=HonourEventType.COMPLETED_WORK,
                scope_type="assignment",
                scope_id=str(ids.assignment),
                reason=reason,
                actor_type="system",
                actor_id=None,
                now=NOW,
                settings=DEFAULTS,
                evidence={"assignment_id": str(ids.assignment), **RECORD_PAYMENT},
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    await asyncio.gather(fire(first, "concurrent one"), fire(second, "concurrent two"))
    rows = [r for r in await event_rows(sessionmaker, worker) if r.role == "worker"]
    assert sorted(r.sequence_no for r in rows) == [1, 2]
    ordered = sorted(rows, key=lambda r: r.sequence_no)
    assert (int(ordered[0].score_before), int(ordered[0].score_after)) == (48, 53)
    assert (int(ordered[1].score_before), int(ordered[1].score_after)) == (53, 58)
    assert all((int(r.delta), int(r.effective_delta)) == (5, 5) for r in rows)


@pytest.mark.parametrize("broken", ["add_outbox", "audit"])
async def test_mandatory_outbox_and_audit_failures_roll_back_mutation(
    sessionmaker: Any,
    truncate_tables: None,
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
) -> None:
    """Notification intent and audit are mandatory: their failure rolls back
    the score mutation itself, leaving no event or outbox/audit rows behind."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError(f"{broken} unavailable")

    if broken == "add_outbox":
        monkeypatch.setattr(honour_repo, "add_outbox", boom)
    else:
        monkeypatch.setattr(honour_service, "audit", boom)
    admin_actor = uuid.uuid4()
    if broken == "audit":
        await _add_admin_row(sessionmaker, admin_actor, role="moderator")
    with pytest.raises(RuntimeError):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.apply_event(
                uow.session,
                user_id=worker,
                role=UserRole("worker"),
                event_type=HonourEventType.COMPLETED_WORK,
                scope_type="assignment",
                scope_id=str(ids.assignment),
                reason="rollback proof",
                actor_type="admin" if broken == "audit" else "system",
                actor_id=admin_actor if broken == "audit" else None,
                now=NOW,
                settings=DEFAULTS,
                evidence={"assignment_id": str(ids.assignment), **RECORD_PAYMENT},
            )
    monkeypatch.undo()
    assert [r for r in await event_rows(sessionmaker, worker) if r.role == "worker"] == []
    profile = await profile_row(sessionmaker, worker, "worker")
    assert int(profile.honour_score) == 50 and profile.jobs_completed == 0
    assert await outbox_keys(sessionmaker) == []


async def test_admin_operation_identity_is_admin_scoped_and_durable(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """The same operation_ref is one durable mutation per admin: replay is a
    no-op, conflicting content is rejected, and different admins with identical
    client keys never collide."""
    user_id = uuid.uuid4()
    await add_user(sessionmaker, user_id, roles=("worker",))
    admin_a, admin_b = uuid.uuid4(), uuid.uuid4()
    await _add_admin_row(sessionmaker, admin_a, role="moderator")
    await _add_admin_row(sessionmaker, admin_b, role="moderator")

    async def adjust(admin_id: uuid.UUID, delta: int, reason: str, ref: str) -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            return await honour_service.admin_adjust(
                uow.session,
                admin=AdminActor(actor_id=admin_id, session_id=uuid.uuid4()),
                user_id=user_id,
                role="worker",
                delta=delta,
                reason=reason,
                operation_ref=ref,
                now=NOW,
                settings=DEFAULTS,
            )

    first = await adjust(admin_a, 3, "admin a one", "gate-shared-ref")
    assert first.duplicate is False
    replay = await adjust(admin_a, 3, "admin a one", "gate-shared-ref")
    assert replay.duplicate is True
    with pytest.raises(Conflict) as denied:
        await adjust(admin_a, 2, "admin a two", "gate-shared-ref")
    assert denied.value.details == {"reason": "conflicting_honour_event_payload"}
    other = await adjust(admin_b, 2, "admin b one", "gate-shared-ref")
    assert other.duplicate is False and other.idempotency_key != first.idempotency_key
    rows = [r for r in await event_rows(sessionmaker, user_id) if r.role == "worker"]
    assert sorted(int(r.delta) for r in rows) == [2, 3]
    profile = await profile_row(sessionmaker, user_id, "worker")
    assert int(profile.honour_score) == 55
    assert profile.jobs_completed == 0 and profile.no_shows == 0


# ---------------------------------------------------------------------------
# HTTP-level durable admin operation identity (Prompt 06 idempotency layer)
# ---------------------------------------------------------------------------


@pytest.fixture
def gate_settings(test_settings: Any) -> Any:
    from base64 import urlsafe_b64encode

    from app.core.security import generate_token

    return test_settings.model_copy(
        update={
            "jwt_secrets": [generate_token()],
            "admin_jwt_secrets": [generate_token()],
            "identity_encryption_keys": [
                urlsafe_b64encode(uuid.uuid4().bytes + uuid.uuid4().bytes).decode()
            ],
        }
    )


async def test_admin_operation_identity_survives_idempotency_key_expiry(
    sessionmaker: Any,
    truncate_tables: None,
    gate_settings: Any,
    frozen_clock: Any,
) -> None:
    """A retry after HTTP idempotency expiry (fresh key, same operation_ref)
    cannot score twice; conflicting content under a stored key is rejected."""
    from app.main import create_app
    from app.modules.admin_auth.credentials import HashSlots
    from app.modules.admin_auth.service import AdminAuth
    from app.modules.reference.seed import run_seed

    await run_seed(sessionmaker)
    user_id, admin_id = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, user_id, roles=("worker",))
    await add_admin(sessionmaker, admin_id)
    service = AdminAuth(sessionmaker, gate_settings, frozen_clock, HashSlots())
    async with UnitOfWork(sessionmaker) as uow:
        admin = await uow.session.raw.get(AdminUser, admin_id)
        assert admin is not None
        pair = await service._issue(uow.session, admin, frozen_clock.now())
        await uow.session.flush()
        # Recent TOTP proof is real persisted state, set exactly as reauth sets it.
        from app.db.models.identity import AdminSession

        record = await uow.session.raw.get(
            AdminSession, service.parse(str(pair["access_token"])).session
        )
        assert record is not None
        record.recent_totp_at = frozen_clock.now()

    headers = {
        "Authorization": f"Bearer {pair['access_token']}",
        "x-request-id": str(uuid.uuid4()),
    }
    body = {
        "user_id": str(user_id),
        "role": "worker",
        "delta": 5,
        "reason": "merge gate op identity",
        "operation_ref": "gate-op-1",
    }
    app = create_app(gate_settings, clock=frozen_clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://mokama.test"
        ) as client,
    ):
        first = await client.post(
            "/api/v1/admin/honour/adjust",
            json=body,
            headers={**headers, "idempotency-key": "expiry-key-1"},
        )
        assert first.status_code == 201, first.text
        assert first.json()["duplicate"] is False
        # Simulated idempotency expiry: a fresh key on the same operation.
        second = await client.post(
            "/api/v1/admin/honour/adjust",
            json=body,
            headers={**headers, "idempotency-key": "expiry-key-2"},
        )
        assert second.status_code == 201, second.text
        assert second.json()["duplicate"] is True
        # Conflicting content under a stored identity is rejected.
        conflict = await client.post(
            "/api/v1/admin/honour/adjust",
            json={**body, "delta": 2, "reason": "merge gate op identity two"},
            headers={**headers, "idempotency-key": "expiry-key-3"},
        )
        assert conflict.status_code == 409, conflict.text

    profile = await profile_row(sessionmaker, user_id, "worker")
    assert int(profile.honour_score) == 55
    rows = [r for r in await event_rows(sessionmaker, user_id) if r.role == "worker"]
    assert len(rows) == 1
    assert rows[0].actor_type == "admin"
    assert rows[0].reason == "merge gate op identity"
    assert await outbox_keys(sessionmaker) != []


# ---------------------------------------------------------------------------
# Appeals, decisions and corrections
# ---------------------------------------------------------------------------


async def test_forward_compensation_reverses_effective_penalty(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """A clamped penalty reverses its effective delta as forward compensation
    on the current score; originals stay verbatim; one full reversal per event;
    corrections are never appealable."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",), score=5)
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_NO_SHOW,
        scope_type="work_day",
        scope_id=str(ids.day),
        reason="no show",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "work_day_id": str(ids.day),
            "no_fault_exception": False,
            "arrival_recorded": False,
        },
    )
    assert (event.requested_delta, event.effective_delta) == (-8, -5)
    # A later unrelated event before the correction.
    adjust_admin = uuid.uuid4()
    await _add_admin_row(sessionmaker, adjust_admin, role="moderator")
    async with UnitOfWork(sessionmaker) as uow:
        await honour_service.admin_adjust(
            uow.session,
            admin=AdminActor(actor_id=adjust_admin, session_id=uuid.uuid4()),
            user_id=worker,
            role="worker",
            delta=3,
            reason="later event",
            operation_ref="gate-later-1",
            now=NOW,
            settings=DEFAULTS,
        )
    assert int((await profile_row(sessionmaker, worker, "worker")).honour_score) == 3

    admin = uuid.uuid4()
    await _add_admin_row(sessionmaker, admin, role="moderator")
    async with UnitOfWork(sessionmaker) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session,
            user_id=worker,
            event_id=event.id,
            statement="GATE-PRIVATE-STATEMENT the no-show was wrong",
            now=NOW,
        )
    async with UnitOfWork(sessionmaker) as uow:
        await honour_service.decide_appeal(
            uow.session,
            admin=AdminActor(actor_id=admin, session_id=uuid.uuid4()),
            appeal_id=uuid.UUID(submitted["id"]),
            decision="approve",
            reason="gate approve",
            now=NOW,
            settings=DEFAULTS,
        )
    rows = [r for r in await event_rows(sessionmaker, worker) if r.role == "worker"]
    corrections = [r for r in rows if r.event_type == "correction"]
    assert len(corrections) == 1
    # Forward compensation: 3 (current) + 5 (effective penalty) = 8.
    assert (int(corrections[0].delta), int(corrections[0].effective_delta)) == (5, 5)
    assert (int(corrections[0].score_before), int(corrections[0].score_after)) == (3, 8)
    originals = [r for r in rows if r.event_type != "correction"]
    assert (int(originals[0].delta), int(originals[0].effective_delta)) == (-8, -5)
    assert (int(originals[0].score_before), int(originals[0].score_after)) == (5, 0)
    assert int((await profile_row(sessionmaker, worker, "worker")).honour_score) == 8

    # One full reversal per original; a second reversal is rejected.
    with pytest.raises((ValidationFailed, Conflict)):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.apply_event(
                uow.session,
                user_id=worker,
                role=UserRole("worker"),
                event_type=HonourEventType.CORRECTION,
                scope_type="honour_event",
                scope_id=str(event.id),
                reason="double reversal attempt",
                actor_type="admin",
                actor_id=admin,
                now=NOW,
                settings=DEFAULTS,
                evidence={"reverses_event_id": str(event.id)},
            )
    # Corrections themselves are never appealable.
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(ValidationFailed) as denied:
            await honour_service.submit_appeal(
                uow.session,
                user_id=worker,
                event_id=corrections[0].id,
                statement="appeal the correction",
                now=NOW,
            )
    assert denied.value.details == {"reason": "event_not_appealable"}


async def test_correction_respects_upper_boundary_and_records_zero_effective(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """A correction that would exceed 100 is recorded with its requested delta
    and zero effective delta, and the appeal outcome is still notified."""
    user_id = uuid.uuid4()
    await add_user(sessionmaker, user_id, roles=("worker",), score=100)
    first = await apply(
        sessionmaker,
        user_id=user_id,
        role="worker",
        event_type=HonourEventType.ADMIN_ADJUST,
        scope_type="admin_operation",
        scope_id=f"{uuid.uuid4()}.gate-penalty-1",
        reason="gate penalty",
        settings=DEFAULTS,
        now=NOW,
        actor_type="admin",
        actor_id=uuid.uuid4(),
        author_delta=-8,
        evidence={"operation_ref": "gate-penalty-1"},
    )
    assert (first.requested_delta, first.effective_delta) == (-8, -8)
    adjust_admin = uuid.uuid4()
    await _add_admin_row(sessionmaker, adjust_admin, role="moderator")
    async with UnitOfWork(sessionmaker) as uow:
        await honour_service.admin_adjust(
            uow.session,
            admin=AdminActor(actor_id=adjust_admin, session_id=uuid.uuid4()),
            user_id=user_id,
            role="worker",
            delta=8,
            reason="restore",
            operation_ref="gate-restore-1",
            now=NOW,
            settings=DEFAULTS,
        )
    assert int((await profile_row(sessionmaker, user_id, "worker")).honour_score) == 100
    admin = uuid.uuid4()
    await _add_admin_row(sessionmaker, admin, role="moderator")
    async with UnitOfWork(sessionmaker) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session, user_id=user_id, event_id=first.id, statement="reverse", now=NOW
        )
    async with UnitOfWork(sessionmaker) as uow:
        await honour_service.decide_appeal(
            uow.session,
            admin=AdminActor(actor_id=admin, session_id=uuid.uuid4()),
            appeal_id=uuid.UUID(submitted["id"]),
            decision="approve",
            reason="gate approve",
            now=NOW,
            settings=DEFAULTS,
        )
    rows = [r for r in await event_rows(sessionmaker, user_id) if r.role == "worker"]
    corrections = [r for r in rows if r.event_type == "correction"]
    assert len(corrections) == 1
    assert (int(corrections[0].delta), int(corrections[0].effective_delta)) == (8, 0)
    assert int((await profile_row(sessionmaker, user_id, "worker")).honour_score) == 100
    keys = await outbox_keys(sessionmaker)
    assert any(key.startswith("honour.appeal_decided:") for key in keys)
    # A correction never emits an ordinary score-change intent.
    assert not any(key.startswith("honour.score_changed:") and "correction" in key for key in keys)


async def test_zero_effective_original_events_are_appealable(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """A consequential event with zero effective delta stays appealable."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",), score=100)
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.FAST_ACCEPT,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason="fast accept",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "assignment_id": str(ids.assignment),
            "request_id": str(ids.request),
            "booking_confirmed": True,
            "payment_mode": "RECORD_ONLY",
        },
    )
    assert (event.requested_delta, event.effective_delta) == (2, 0)
    async with UnitOfWork(sessionmaker) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session, user_id=worker, event_id=event.id, statement="review this", now=NOW
        )
    assert submitted["id"]
    assert int((await profile_row(sessionmaker, worker, "worker")).honour_score) == 100


async def test_concurrent_reviewers_permit_at_most_one_final_decision(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Two concurrent reviewers cannot both decide; the reason persists and
    the appeal never reopens automatically."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_CANCEL,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason="cancel",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "assignment_id": str(ids.assignment),
            "cancelled_at": (NOW + dt.timedelta(hours=1)).isoformat(),
        },
    )
    async with UnitOfWork(sessionmaker) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session, user_id=worker, event_id=event.id, statement="please review", now=NOW
        )
    admin = uuid.uuid4()
    await _add_admin_row(sessionmaker, admin, role="moderator")

    async def decide(decision: str, reason: str) -> str:
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.decide_appeal(
                uow.session,
                admin=AdminActor(actor_id=admin, session_id=uuid.uuid4()),
                appeal_id=uuid.UUID(submitted["id"]),
                decision=decision,
                reason=reason,
                now=NOW,
                settings=DEFAULTS,
            )
        return "decided"

    outcomes = await asyncio.gather(
        decide("approve", "gate approve"),
        decide("reject", "gate reject"),
        return_exceptions=True,
    )
    assert outcomes.count("decided") == 1
    assert sum(1 for item in outcomes if isinstance(item, Exception)) == 1
    async with UnitOfWork(sessionmaker) as uow:
        appeal = await uow.session.raw.get(HonourAppeal, submitted["id"])
        assert appeal is not None
        assert appeal.state in {"approved", "rejected"}
        assert appeal.reason in {"gate approve", "gate reject"}
    with pytest.raises(Conflict) as denied:
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.decide_appeal(
                uow.session,
                admin=AdminActor(actor_id=admin, session_id=uuid.uuid4()),
                appeal_id=uuid.UUID(submitted["id"]),
                decision="approve",
                reason="late decision",
                now=NOW,
                settings=DEFAULTS,
            )
    assert denied.value.details == {"reason": "appeal_already_decided"}


async def test_decision_authority_is_rechecked_in_the_mutation_transaction(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """super_admin may decide; a non-active admin is rejected inside the
    mutation transaction even with a valid request identity."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_CANCEL,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason="cancel",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "assignment_id": str(ids.assignment),
            "cancelled_at": (NOW + dt.timedelta(hours=1)).isoformat(),
        },
    )
    async with UnitOfWork(sessionmaker) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session, user_id=worker, event_id=event.id, statement="please review", now=NOW
        )
    super_admin = uuid.uuid4()
    await _add_admin_row(sessionmaker, super_admin, role="super_admin")
    async with UnitOfWork(sessionmaker) as uow:
        await honour_service.decide_appeal(
            uow.session,
            admin=AdminActor(actor_id=super_admin, session_id=uuid.uuid4()),
            appeal_id=uuid.UUID(submitted["id"]),
            decision="approve",
            reason="gate super admin",
            now=NOW,
            settings=DEFAULTS,
        )

    ids2 = await _booking(sessionmaker, worker=worker, employer=employer)
    event2 = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_CANCEL,
        scope_type="assignment",
        scope_id=str(ids2.assignment),
        reason="cancel two",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "assignment_id": str(ids2.assignment),
            "cancelled_at": (NOW + dt.timedelta(hours=1)).isoformat(),
        },
    )
    async with UnitOfWork(sessionmaker) as uow:
        submitted2 = await honour_service.submit_appeal(
            uow.session, user_id=worker, event_id=event2.id, statement="review two", now=NOW
        )
    disabled = uuid.uuid4()
    await _add_admin_row(sessionmaker, disabled, role="moderator")
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get(AdminUser, disabled)
        assert row is not None
        row.status = "disabled"
    with pytest.raises(Forbidden):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.decide_appeal(
                uow.session,
                admin=AdminActor(actor_id=disabled, session_id=uuid.uuid4()),
                appeal_id=uuid.UUID(submitted2["id"]),
                decision="approve",
                reason="gate disabled",
                now=NOW,
                settings=DEFAULTS,
            )


async def test_appeal_statement_is_bounded(sessionmaker: Any, truncate_tables: None) -> None:
    """Appeal evidence stays bounded at the service boundary."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_CANCEL,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason="cancel",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "assignment_id": str(ids.assignment),
            "cancelled_at": (NOW + dt.timedelta(hours=1)).isoformat(),
        },
    )
    for statement in ("", "   ", "x" * 2001):
        with pytest.raises(ValidationFailed):
            async with UnitOfWork(sessionmaker) as uow:
                await honour_service.submit_appeal(
                    uow.session, user_id=worker, event_id=event.id, statement=statement, now=NOW
                )


# ---------------------------------------------------------------------------
# Restricted runtime execution as the authenticated mokama_app role
# ---------------------------------------------------------------------------


async def _runtime_engine(test_database_url: str) -> tuple[Any, Any, Any]:
    """Owner engine + a real mokama_app engine with a throwaway password."""
    from sqlalchemy.engine import make_url

    password = secrets.token_urlsafe(24)
    owner_engine = create_async_engine(test_database_url, poolclass=sa.pool.NullPool)
    async with owner_engine.begin() as connection:
        command = await connection.scalar(
            text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
            {"password": password},
        )
        await connection.execute(text(command))
    runtime_engine = create_async_engine(
        make_url(test_database_url).set(username="mokama_app", password=password),
        poolclass=sa.pool.NullPool,
    )
    return owner_engine, runtime_engine, password


async def test_mokama_app_restricted_runtime_executes_honour_paths(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """Score mutation, history, event, audit and outbox paths execute as the
    real restricted runtime role; direct mutation of the append-only honour
    log is denied."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",), score=42)
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason="restricted runtime",
        settings=DEFAULTS,
        now=NOW,
        evidence={"assignment_id": str(ids.assignment), **RECORD_PAYMENT},
    )
    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    try:
        async with runtime_engine.begin() as connection:
            assert await connection.scalar(text("SELECT current_user")) == "mokama_app"
            result = await connection.execute(
                text(
                    "UPDATE worker_profiles SET honour_score = honour_score + 5 "
                    "WHERE user_id = :uid"
                ),
                {"uid": str(worker)},
            )
            assert result.rowcount == 1
            history = (
                await connection.execute(
                    text(
                        "SELECT idempotency_key, delta, effective_delta FROM honour_events "
                        "WHERE user_id = :uid AND role = 'worker' ORDER BY sequence_no"
                    ),
                    {"uid": str(worker)},
                )
            ).all()
            assert len(history) == 1 and history[0][1] == 5
            await connection.execute(
                text(
                    "INSERT INTO audit_log (id, actor_type, actor_id, action, entity_type, "
                    "entity_id, reason, before, after) VALUES "
                    "(:id, 'system', NULL, 'honour.event_applied', 'honour_event', :target, "
                    "'restricted runtime', NULL, NULL)"
                ),
                {"id": str(uuid.uuid4()), "target": str(event.id)},
            )
            await connection.execute(
                text(
                    "INSERT INTO outbox_events (id, event_key, event_type, aggregate_type, "
                    "aggregate_id, payload, status, attempts, next_attempt_at) VALUES "
                    "(:id, :key, 'honour.score_changed', 'honour_events', "
                    ":target, CAST(:payload AS jsonb), 'pending', 0, now())"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "key": f"honour.score_changed:{event.idempotency_key}:manual",
                    "target": str(event.id),
                    "payload": f'{{"user_id": "{worker}", "role": "worker", "language": "en"}}',
                },
            )
            await connection.execute(
                text(
                    "INSERT INTO honour_events (id, user_id, role, event_type, delta, "
                    "effective_delta, score_before, score_after, sequence_no, reason, "
                    "actor_type, actor_id, idempotency_key, reverses_event_id) VALUES "
                    "(:id, :uid, 'worker', 'correction', -5, -5, 47, 42, 2, "
                    "'gate correction', 'admin', NULL, :key, :reverses)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "uid": str(worker),
                    "key": build_event_key(
                        "correction", "honour_event", str(event.id), worker, "worker"
                    ),
                    "reverses": str(event.id),
                },
            )
        for statement in (
            "UPDATE honour_events SET reason = 'tampered'",
            "DELETE FROM honour_events",
            "TRUNCATE honour_events",
        ):
            with pytest.raises(sa.exc.ProgrammingError):
                async with runtime_engine.begin() as connection:
                    await connection.execute(text(statement))
    finally:
        await owner_engine.dispose()
        await runtime_engine.dispose()


async def test_db_boundary_rejects_malformed_reversal_writes(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """The foreign keys, the partial unique reversal index and the deferred
    assignment-party trigger reject malformed writes even from the runtime
    role; nothing partial survives."""
    worker, other = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, other, roles=("worker",))
    employer = uuid.uuid4()
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason="boundary proof",
        settings=DEFAULTS,
        now=NOW,
        evidence={"assignment_id": str(ids.assignment), **RECORD_PAYMENT},
    )
    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    insert_sql = text(
        "INSERT INTO honour_events (id, user_id, role, event_type, delta, effective_delta, "
        "score_before, score_after, sequence_no, reason, actor_type, actor_id, "
        "idempotency_key, reverses_event_id, appeal_id, assignment_id) "
        "VALUES (:id, :uid, 'worker', 'correction', -5, -5, 47, 42, :seq, 'gate', 'admin', "
        "NULL, :key, :reverses, :appeal, :assignment)"
    )
    try:
        # Wrong-subject reversal: the composite FK rejects another subject's
        # link to the original event immediately.
        with pytest.raises(sa.exc.DBAPIError):
            async with runtime_engine.begin() as connection:
                await connection.execute(
                    insert_sql,
                    {
                        "id": str(uuid.uuid4()),
                        "uid": str(other),
                        "seq": 1,
                        "key": "gate-wrong-subject",
                        "reverses": str(event.id),
                        "appeal": None,
                        "assignment": None,
                    },
                )
        # Unrelated-appeal link: the appeal FK rejects it.
        with pytest.raises(sa.exc.DBAPIError):
            async with runtime_engine.begin() as connection:
                await connection.execute(
                    insert_sql,
                    {
                        "id": str(uuid.uuid4()),
                        "uid": str(worker),
                        "seq": 2,
                        "key": "gate-unrelated-appeal",
                        "reverses": str(event.id),
                        "appeal": str(uuid.uuid4()),
                        "assignment": None,
                    },
                )
        # One reversal per original: the partial unique index rejects a
        # second reversal even with a different identity.
        first_reversal = {
            "id": str(uuid.uuid4()),
            "uid": str(worker),
            "seq": 2,
            "key": "gate-reversal-1",
            "reverses": str(event.id),
            "appeal": None,
            "assignment": None,
        }
        async with runtime_engine.begin() as connection:
            await connection.execute(insert_sql, first_reversal)
        with pytest.raises(sa.exc.DBAPIError):
            async with runtime_engine.begin() as connection:
                await connection.execute(
                    insert_sql,
                    {**first_reversal, "id": str(uuid.uuid4()), "key": "gate-reversal-2"},
                )
        # Assignment-party trigger (deferred): a fresh event naming an
        # assignment that belongs to another worker passes the INSERT but is
        # rejected at COMMIT — nothing partial is committed.
        with pytest.raises(sa.exc.DBAPIError):
            async with runtime_engine.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO honour_events (id, user_id, role, event_type, delta, "
                        "effective_delta, score_before, score_after, sequence_no, reason, "
                        "actor_type, actor_id, idempotency_key, assignment_id) VALUES "
                        "(:id, :uid, 'worker', 'completed_work', 5, 5, 50, "
                        "55, 9, 'gate wrong party', 'system', NULL, :key, :assignment)"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "uid": str(other),
                        "key": "gate-wrong-party",
                        "assignment": str(ids.assignment),
                    },
                )
        async with runtime_engine.begin() as connection:
            remaining = await connection.scalar(
                text(
                    "SELECT count(*) FROM honour_events WHERE idempotency_key = 'gate-wrong-party'"
                )
            )
            assert remaining == 0
    finally:
        await owner_engine.dispose()
        await runtime_engine.dispose()


# ---------------------------------------------------------------------------
# Notification materialization through the Prompt 07 outbox pipeline
# ---------------------------------------------------------------------------


async def test_honour_intents_materialize_through_prompt07_pipeline(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Any,
    frozen_clock: Any,
    test_redis_url: str,
) -> None:
    """Honour intents reach real Notification rows through the existing
    publisher: score changes and appeal outcomes materialize, zero-weight
    events stay silent, reruns never duplicate, bodies carry no private
    evidence and payloads only the allowlisted parameters."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason="materialization",
        settings=DEFAULTS,
        now=NOW,
        evidence={"assignment_id": str(ids.assignment), **RECORD_PAYMENT},
    )
    zero = await apply(
        sessionmaker,
        user_id=employer,
        role="employer",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason="materialization",
        settings=DEFAULTS,
        now=NOW,
        evidence={"assignment_id": str(ids.assignment), **RECORD_PAYMENT},
    )
    assert zero.effective_delta == 0
    admin = uuid.uuid4()
    await _add_admin_row(sessionmaker, admin, role="moderator")
    target = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_CANCEL,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason="cancel",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "assignment_id": str(ids.assignment),
            "cancelled_at": (NOW + dt.timedelta(hours=1)).isoformat(),
        },
    )
    async with UnitOfWork(sessionmaker) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session,
            user_id=worker,
            event_id=target.id,
            statement="GATE-PRIVATE-STATEMENT-42",
            now=NOW,
        )
    async with UnitOfWork(sessionmaker) as uow:
        await honour_service.decide_appeal(
            uow.session,
            admin=AdminActor(actor_id=admin, session_id=uuid.uuid4()),
            appeal_id=uuid.UUID(submitted["id"]),
            decision="reject",
            reason="gate reject",
            now=NOW,
            settings=DEFAULTS,
        )

    keys = await outbox_keys(sessionmaker)
    assert sum(1 for key in keys if key.startswith("honour.score_changed:")) == 2
    assert sum(1 for key in keys if key.startswith("honour.appeal_decided:")) == 1
    # Payloads carry only the allowlisted parameters — no statements, no
    # evidence, no administrative notes.
    async with UnitOfWork(sessionmaker) as uow:
        payloads = (await uow.session.raw.scalars(select(OutboxEvent.payload))).all()
    for payload in payloads:
        assert set(payload) <= {"user_id", "role", "state", "language"}

    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    try:
        # The claim window is real: advance the frozen clock past the intents'
        # next_attempt_at before publishing.
        claim_after = NOW + dt.timedelta(minutes=1)
        frozen_clock.advance(seconds=(claim_after - frozen_clock.now()).total_seconds())
        publisher = OutboxPublisher(sessionmaker, test_settings, frozen_clock, redis_client)
        result = await publisher.run_once(batch_size=10)
        assert result == {"claimed": 3, "processed": 3, "failed": 0}
        async with UnitOfWork(sessionmaker) as uow:
            notifications = list(
                (
                    await uow.session.raw.scalars(
                        select(Notification).where(Notification.user_id == worker)
                    )
                ).all()
            )
            employer_notifications = (
                await uow.session.raw.scalars(
                    select(Notification).where(Notification.user_id == employer)
                )
            ).all()
        assert len(notifications) == 3
        types = sorted(notification.notification_type for notification in notifications)
        assert types == ["honour_appeal_decided", "honour_changed", "honour_changed"]
        assert not employer_notifications  # zero-weight events stay silent
        for notification in notifications:
            assert notification.rendered_body is not None
            assert "GATE-PRIVATE-STATEMENT-42" not in (notification.rendered_title or "")
            assert "GATE-PRIVATE-STATEMENT-42" not in notification.rendered_body
        # Durable dedupe: a second pass claims nothing and adds nothing.
        rerun = await publisher.run_once(batch_size=10)
        assert rerun == {"claimed": 0, "processed": 0, "failed": 0}
        async with UnitOfWork(sessionmaker) as uow:
            total = await uow.session.raw.scalar(select(func.count()).select_from(Notification))
        assert total == 3
    finally:
        await redis_client.aclose()


# ---------------------------------------------------------------------------
# HONOUR_VERIFY on real persisted data
# ---------------------------------------------------------------------------


async def test_honour_verify_detection_battery_and_no_false_positives(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """A valid chain verifies clean; each class of persisted corruption is
    detected; alerts dedupe on rerun; eventless profiles follow the documented
    baseline; the run never mutates score or event rows."""
    profiles: dict[str, uuid.UUID] = {
        name: uuid.uuid4()
        for name in ("clean", "gap", "clamp", "effective", "discontinuity", "profile", "eventless")
    }
    for user_id in profiles.values():
        await add_user(sessionmaker, user_id, roles=("worker",))

    async def two_events(user_id: uuid.UUID) -> None:
        employer = uuid.uuid4()
        await add_user(sessionmaker, employer, roles=("employer",))
        for step in range(2):
            ids = await _booking(sessionmaker, worker=user_id, employer=employer)
            await apply(
                sessionmaker,
                user_id=user_id,
                role="worker",
                event_type=HonourEventType.FAST_ACCEPT,
                scope_type="assignment",
                scope_id=str(ids.assignment),
                reason=f"verify chain {step}",
                settings=DEFAULTS,
                now=NOW,
                evidence={
                    "assignment_id": str(ids.assignment),
                    "request_id": str(ids.request),
                    "booking_confirmed": True,
                    "payment_mode": "RECORD_ONLY",
                },
            )

    for name in ("clean", "gap", "clamp", "effective", "discontinuity", "profile"):
        await two_events(profiles[name])

    async def tamper(sql: str, **params: Any) -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.raw.execute(text(sql), params)

    async def last_id(name: str) -> str:
        rows = await event_rows(sessionmaker, profiles[name])
        return str(rows[-1].id)

    await tamper(
        "UPDATE honour_events SET sequence_no = 9 WHERE id = CAST(:row_id AS uuid)",
        row_id=await last_id("gap"),
    )
    await tamper(
        "UPDATE honour_events SET score_after = 99 WHERE id = CAST(:row_id AS uuid)",
        row_id=await last_id("clamp"),
    )
    await tamper(
        "UPDATE honour_events SET effective_delta = 99 WHERE id = CAST(:row_id AS uuid)",
        row_id=await last_id("effective"),
    )
    await tamper(
        "UPDATE honour_events SET score_before = 1 WHERE id = CAST(:row_id AS uuid)",
        row_id=await last_id("discontinuity"),
    )
    await tamper(
        "UPDATE worker_profiles SET honour_score = 1 WHERE user_id = CAST(:row_id AS uuid)",
        row_id=str(profiles["profile"]),
    )

    report = await honour_verify.run_verification(sessionmaker, now=NOW)
    by_user: dict[str, set[str]] = {}
    for finding in report.discrepancies:
        by_user.setdefault(finding.user_id, set()).add(finding.kind)
    assert "sequence_gap" in by_user.get(str(profiles["gap"]), set())
    assert "clamp_violation" in by_user.get(str(profiles["clamp"]), set())
    assert "effective_delta_mismatch" in by_user.get(str(profiles["effective"]), set())
    assert "score_discontinuity" in by_user.get(str(profiles["discontinuity"]), set())
    assert "profile_mismatch" in by_user.get(str(profiles["profile"]), set())
    # The valid chain produces no findings — no false mismatch on good data.
    assert str(profiles["clean"]) not in by_user
    # Documented missing-genesis baseline: eventless profiles are counted,
    # never fabricated as discrepancies.
    assert report.eventless_profiles >= 1
    assert str(profiles["eventless"]) not in by_user
    assert report.new_alerts == len({f.content_key for f in report.discrepancies})

    # Durable content-deduplicated alerts: an identical rerun raises none.
    rerun = await honour_verify.run_verification(sessionmaker, now=NOW)
    assert rerun.new_alerts == 0
    assert rerun.suppressed_alerts >= report.new_alerts

    # The run never mutates score or event rows.
    async with UnitOfWork(sessionmaker) as uow:
        events_before = (
            await uow.session.raw.execute(
                text(
                    "SELECT id, sequence_no, delta, effective_delta, score_before, score_after "
                    "FROM honour_events ORDER BY id"
                )
            )
        ).all()
        scores_before = (
            await uow.session.raw.execute(
                text("SELECT user_id, honour_score FROM worker_profiles ORDER BY user_id")
            )
        ).all()
    await honour_verify.run_verification(sessionmaker, now=NOW)
    async with UnitOfWork(sessionmaker) as uow:
        events_after = (
            await uow.session.raw.execute(
                text(
                    "SELECT id, sequence_no, delta, effective_delta, score_before, score_after "
                    "FROM honour_events ORDER BY id"
                )
            )
        ).all()
        scores_after = (
            await uow.session.raw.execute(
                text("SELECT user_id, honour_score FROM worker_profiles ORDER BY user_id")
            )
        ).all()
    assert events_before == events_after
    assert scores_before == scores_after


async def test_honour_verify_repeatable_read_under_concurrent_writes(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Concurrent committed writes never tear the snapshot: verification
    reports no false mismatch while events land."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    first = await _booking(sessionmaker, worker=worker, employer=employer)
    second = await _booking(sessionmaker, worker=worker, employer=employer)

    async def fire(ids: SimpleNamespace) -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.apply_event(
                uow.session,
                user_id=worker,
                role=UserRole("worker"),
                event_type=HonourEventType.COMPLETED_WORK,
                scope_type="assignment",
                scope_id=str(ids.assignment),
                reason="concurrent write",
                actor_type="system",
                actor_id=None,
                now=NOW,
                settings=DEFAULTS,
                evidence={"assignment_id": str(ids.assignment), **RECORD_PAYMENT},
            )
            await asyncio.sleep(0)

    report, *_ = await asyncio.gather(
        honour_verify.run_verification(sessionmaker, now=NOW), fire(first), fire(second)
    )
    assert report.discrepancies == []


# ---------------------------------------------------------------------------
# Confidentiality spot-checks
# ---------------------------------------------------------------------------


async def test_honour_paths_leak_no_sensitive_material(
    sessionmaker: Any, truncate_tables: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Logs, audit metadata and outbox payloads across the Honour paths carry
    no credentials, private appeal evidence, dispute material or admin-only
    notes."""
    from app.db.models.disputes import Dispute

    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    ids = await _booking(sessionmaker, worker=worker, employer=employer)
    dispute_id = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            Dispute(
                id=dispute_id,
                kind="FINANCIAL",
                scope_type="job",
                job_id=ids.job,
                raised_by=worker,
                raised_by_role="worker",
                against_user_id=employer,
                category="non_payment",
                description="GATE-DISPUTE-MATERIAL-77",
                status="RESOLVED",
                decision="FAVOUR_WORKER",
                decided_at=NOW,
            )
        )
    await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.DISPUTE_WON,
        scope_type="dispute",
        scope_id=str(dispute_id),
        reason="dispute won",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "dispute_id": str(dispute_id),
            "fault_attributed_to": str(employer),
        },
    )
    admin = uuid.uuid4()
    await _add_admin_row(sessionmaker, admin, role="moderator")
    event = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_CANCEL,
        scope_type="assignment",
        scope_id=str(ids.assignment),
        reason="cancel",
        settings=DEFAULTS,
        now=NOW,
        evidence={
            "assignment_id": str(ids.assignment),
            "cancelled_at": (NOW + dt.timedelta(hours=1)).isoformat(),
        },
    )
    with caplog.at_level(logging.DEBUG):
        async with UnitOfWork(sessionmaker) as uow:
            submitted = await honour_service.submit_appeal(
                uow.session,
                user_id=worker,
                event_id=event.id,
                statement="GATE-PRIVATE-STATEMENT-99",
                now=NOW,
            )
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.decide_appeal(
                uow.session,
                admin=AdminActor(actor_id=admin, session_id=uuid.uuid4()),
                appeal_id=uuid.UUID(submitted["id"]),
                decision="approve",
                reason="gate approve",
                now=NOW,
                settings=DEFAULTS,
            )
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.admin_adjust(
                uow.session,
                admin=AdminActor(actor_id=admin, session_id=uuid.uuid4()),
                user_id=worker,
                role="worker",
                delta=-3,
                reason="GATE-ADMIN-NOTE-61",
                operation_ref="gate-confidential-1",
                now=NOW,
                settings=DEFAULTS,
            )

    logged = caplog.text
    for secret in (
        "GATE-PRIVATE-STATEMENT-99",
        "GATE-DISPUTE-MATERIAL-77",
        "password",
        "token",
        "secret",
    ):
        assert secret not in logged
    async with UnitOfWork(sessionmaker) as uow:
        outbox_payloads = (await uow.session.raw.scalars(select(OutboxEvent.payload))).all()
        audits = (await uow.session.raw.scalars(select(AuditLog))).all()
    for payload in outbox_payloads:
        assert set(payload) <= {"user_id", "role", "state", "language"}
        assert "GATE-PRIVATE-STATEMENT-99" not in json.dumps(payload)
    # Audit metadata keeps only the bounded reason — no statement bodies, no
    # dispute descriptions, no evidence payloads.
    assert audits
    for row in audits:
        assert "GATE-PRIVATE-STATEMENT-99" not in json.dumps(row.after or {})
        assert "GATE-DISPUTE-MATERIAL-77" not in json.dumps(row.after or {})
        assert "GATE-ADMIN-NOTE-61" not in json.dumps(row.after or {})
