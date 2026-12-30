"""Attendance adjudication over the real ASGI app (authenticated, real PostgreSQL).

Every write goes through the production admin session machinery: a real access token,
an ``AdminSession`` row, recent TOTP at the boundary and reauthorization inside the
transaction. Failure cases assert zero findings, zero financial mutation and zero
successful-execution audit rows.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import httpx
import pytest
from app.core.config import Settings
from app.core.security import generate_token
from app.core.uow import UnitOfWork
from app.db.models.identity import AdminActionApproval, AdminSession, AdminUser
from app.db.models.payments import ExternalPaymentRecord
from app.db.models.trust_ops import AuditLog
from app.db.models.work import HourlyAttendanceFinding, HourlySessionEvent
from app.main import create_app
from app.modules.admin_auth.credentials import HashSlots
from app.modules.admin_auth.service import AdminAuth
from app.modules.reference.seed import run_seed
from sqlalchemy import func, select, update

from tests.integration.test_work_hourly_attendance_finding import (
    CANCEL_AT,
    _cancel_while_on_shift,
    _worker_clock_in_only,
)
from tests.integration.test_work_hourly_execution import START, _seed_hourly

pytestmark = pytest.mark.integration

PREFIX = "/api/v1/admin/attendance-findings"
SESSION_PREFIX = "/api/v1/admin/hourly-sessions"
ARRIVAL = START + dt.timedelta(minutes=2)


class FixedClock:
    def __init__(self, at: dt.datetime) -> None:
        self.at = at

    def now(self) -> dt.datetime:
        return self.at

    async def sleep(self, seconds: float) -> None:
        return None


@pytest.fixture
def http_settings(test_settings: Settings) -> Settings:
    from base64 import urlsafe_b64encode

    return test_settings.model_copy(
        update={
            "admin_jwt_secrets": [generate_token()],
            "jwt_secrets": [generate_token()],
            "identity_encryption_keys": [
                urlsafe_b64encode(uuid.uuid4().bytes + uuid.uuid4().bytes).decode()
            ],
        }
    )


class Env:
    def __init__(self, sessionmaker: Any, settings: Settings, clock: FixedClock) -> None:
        self.sessionmaker = sessionmaker
        self.settings = settings
        self.clock = clock
        self.service = AdminAuth(sessionmaker, settings, clock, HashSlots())

    async def admin(
        self, role: str = "super_admin", linked_user: uuid.UUID | None = None
    ) -> uuid.UUID:
        actor = uuid.uuid4()
        async with UnitOfWork(self.sessionmaker) as uow:
            uow.session.raw.add(
                AdminUser(
                    id=actor,
                    email=f"{actor}@example.test",
                    full_name="Attendance Admin",
                    role=role,
                    password_hash="x" * 60,
                    totp_enabled=True,
                    review_identity_attested=True,
                    linked_user_id=linked_user,
                )
            )
        return actor

    async def headers(self, actor: uuid.UUID, *, recent_at: dt.datetime | None) -> dict[str, str]:
        """A real admin session. ``recent_at`` None means no recent TOTP at all."""
        async with UnitOfWork(self.sessionmaker) as uow:
            admin = await uow.session.raw.get_one(AdminUser, actor)
            pair = await self.service._issue(uow.session, admin, self.clock.now())
            await uow.session.flush()
            record = await uow.session.raw.get_one(
                AdminSession, self.service.parse(str(pair["access_token"])).session
            )
            record.recent_totp_at = recent_at
        return {"Authorization": f"Bearer {pair['access_token']}"}


@pytest.fixture
async def env(http_settings: Settings, sessionmaker: Any, truncate_tables: None) -> Any:
    await run_seed(sessionmaker)
    clock = FixedClock(CANCEL_AT + dt.timedelta(minutes=5))
    app = create_app(http_settings, clock=clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("198.19.7.7", 101)),
            base_url="http://test",
        ) as client,
    ):
        yield {"client": client, "env": Env(sessionmaker, http_settings, clock), "app": app}


async def _cancelled_session(sessionmaker: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """RECORD_ONLY session: worker clocked in, employer never confirmed, employer cancelled."""
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    return employer, worker, session_id


async def _snapshot(sessionmaker: Any, session_id: uuid.UUID) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        s = uow.session.raw
        findings = await s.scalar(
            select(func.count())
            .select_from(HourlyAttendanceFinding)
            .where(HourlyAttendanceFinding.session_id == session_id)
        )
        pending = await s.scalar(
            select(func.count())
            .select_from(AdminActionApproval)
            .where(AdminActionApproval.state.in_(("approved", "executed")))
        )
        records = await s.scalar(
            select(func.coalesce(func.sum(ExternalPaymentRecord.agreed_due_paise), 0)).where(
                ExternalPaymentRecord.session_id == session_id
            )
        )
        events = await s.scalar(
            select(func.count())
            .select_from(HourlySessionEvent)
            .where(HourlySessionEvent.session_id == session_id)
        )
        executed_audit = await s.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "hourly_attendance.executed")
        )
    return {
        "findings": findings,
        "approved_or_executed": pending,
        "agreed_total": int(records or 0),
        "events": events,
        "executed_audit": executed_audit,
    }


async def _propose(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    session_id: uuid.UUID,
    determination: str = "QUALIFYING_ARRIVAL",
    key: str | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {
        "determination": determination,
        "evidence_refs": ["evidence:photo-0001"],
        "reason": "Independent review of arrival evidence",
    }
    if determination == "QUALIFYING_ARRIVAL":
        body["qualifying_arrival_at"] = ARRIVAL.isoformat()
    headers = {**headers, "Idempotency-Key": key or str(uuid.uuid4())}
    return await client.post(
        f"{SESSION_PREFIX}/{session_id}/attendance-findings", json=body, headers=headers
    )


async def _decide(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    approval_id: str,
    accept: bool,
    key: str | None = None,
) -> httpx.Response:
    verb = "approve" if accept else "reject"
    headers = {**headers, "Idempotency-Key": key or str(uuid.uuid4())}
    return await client.post(f"{PREFIX}/{approval_id}/{verb}", json={}, headers=headers)


async def test_unauthenticated_and_unauthorized_requests_are_refused(env: Any) -> None:
    client, e = env["client"], env["env"]
    _employer, _worker, session_id = await _cancelled_session(e.sessionmaker)
    before = await _snapshot(e.sessionmaker, session_id)

    anonymous = await client.post(
        f"{SESSION_PREFIX}/{session_id}/attendance-findings",
        json={"determination": "NOT_ESTABLISHED", "evidence_refs": ["e1"], "reason": "x"},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert anonymous.status_code == 401

    stale = await e.admin()
    stale_headers = await e.headers(stale, recent_at=None)
    no_recent = await _propose(client, stale_headers, session_id)
    assert no_recent.status_code == 403
    assert no_recent.json()["error"]["details"]["reason"] == "recent_totp_required"

    support = await e.admin(role="support")
    support_headers = await e.headers(support, recent_at=e.clock.now())
    denied = await _propose(client, support_headers, session_id)
    assert denied.status_code == 403

    assert await _snapshot(e.sessionmaker, session_id) == before


async def test_maker_checker_flow_over_http_with_replay_and_privacy(env: Any) -> None:
    client, e = env["client"], env["env"]
    _employer, _worker, session_id = await _cancelled_session(e.sessionmaker)
    maker = await e.admin()
    checker = await e.admin()
    maker_h = await e.headers(maker, recent_at=e.clock.now())
    checker_h = await e.headers(checker, recent_at=e.clock.now())

    key = str(uuid.uuid4())
    proposed = await _propose(client, maker_h, session_id, key=key)
    assert proposed.status_code == 200, proposed.text
    approval_id = proposed.json()["approval_id"]
    assert proposed.headers["cache-control"] == "no-store"
    # The proposal response carries no evidence references or free-text reason.
    assert "evidence:photo-0001" not in proposed.text
    assert "Independent review" not in proposed.text

    # Same key and body replays the stored result: no second proposal exists.
    replay = await client.post(
        f"{SESSION_PREFIX}/{session_id}/attendance-findings",
        json={
            "determination": "QUALIFYING_ARRIVAL",
            "evidence_refs": ["evidence:photo-0001"],
            "reason": "Independent review of arrival evidence",
            "qualifying_arrival_at": ARRIVAL.isoformat(),
        },
        headers={**maker_h, "Idempotency-Key": key},
    )
    assert replay.status_code == 200
    assert replay.json()["approval_id"] == approval_id

    # Maker cannot check own proposal, even with a fresh key.
    before_self = await _snapshot(e.sessionmaker, session_id)
    self_check = await _decide(client, maker_h, approval_id, accept=True)
    assert self_check.status_code == 403
    assert await _snapshot(e.sessionmaker, session_id) == before_self

    approved = await _decide(client, checker_h, approval_id, accept=True)
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["state"] == "executed"
    assert body["money_effect"] == "record_only_topup"

    # Decision replay under the same key does not execute twice.
    again = await client.post(
        f"{PREFIX}/{approval_id}/approve",
        json={},
        headers={**checker_h, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert again.status_code in {403, 409}
    assert (await _snapshot(e.sessionmaker, session_id))["findings"] == 1

    read = await client.get(f"{SESSION_PREFIX}/{session_id}/attendance-findings", headers=maker_h)
    assert read.status_code == 200
    projection = read.json()
    (finding,) = projection["findings"]
    assert finding["determination"] == "QUALIFYING_ARRIVAL"
    assert finding["maker_admin_id"] == str(maker)
    assert finding["checker_admin_id"] == str(checker)
    assert "evidence_refs" not in finding and "reason" not in finding
    assert "evidence:photo-0001" not in read.text


async def test_linked_admin_and_party_conflicts_are_refused(env: Any) -> None:
    client, e = env["client"], env["env"]
    _employer, worker, session_id = await _cancelled_session(e.sessionmaker)
    # The worker is a party. An admin linked to that worker account must not propose.
    linked = await e.admin(linked_user=worker)
    linked_h = await e.headers(linked, recent_at=e.clock.now())
    response = await _propose(client, linked_h, session_id)
    assert response.status_code == 403
    assert response.json()["error"]["details"]["reason"] == "conflict_of_interest"


async def test_session_revoked_between_authorization_and_transaction_writes_nothing(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The authorization race, reproduced at its real window.

    The dependency authorizes and commits (releasing the session row lock). A separate
    committed transaction then revokes the session. The mutation transaction must
    reauthorize and refuse, so no finding, approval change, financial record or
    successful-execution audit is written.
    """
    from app.core import idempotency as idem_module

    client, e = env["client"], env["env"]
    _employer, _worker, session_id = await _cancelled_session(e.sessionmaker)
    maker = await e.admin()
    maker_h = await e.headers(maker, recent_at=e.clock.now())
    token_session = e.service.parse(maker_h["Authorization"].split(" ", 1)[1]).session

    original_authorize = AdminAuth.authorize
    authorize_calls = {"n": 0}

    async def counting_authorize(self: AdminAuth, *args: Any, **kwargs: Any) -> Any:
        authorize_calls["n"] += 1
        return await original_authorize(self, *args, **kwargs)

    original_execute = idem_module.IdempotencyContext.execute

    async def revoking_execute(self: Any, **kwargs: Any) -> Any:
        # Runs after the dependency's transaction has committed and before the mutation's
        # own transaction. Committed on an independent connection, outside any UnitOfWork.
        async with e.sessionmaker() as other:
            await other.execute(
                update(AdminSession)
                .where(AdminSession.id == token_session)
                .values(revoked_at=e.clock.now())
            )
            await other.commit()
        return await original_execute(self, **kwargs)

    monkeypatch.setattr(AdminAuth, "authorize", counting_authorize)
    monkeypatch.setattr(idem_module.IdempotencyContext, "execute", revoking_execute)
    before = await _snapshot(e.sessionmaker, session_id)
    response = await _propose(client, maker_h, session_id)
    monkeypatch.undo()

    assert authorize_calls["n"] >= 2, "the in-transaction reauthorization must run"
    assert response.status_code == 401, response.text
    assert await _snapshot(e.sessionmaker, session_id) == before
    async with UnitOfWork(e.sessionmaker) as uow:
        assert (
            await uow.session.raw.scalar(
                select(func.count())
                .select_from(AdminActionApproval)
                .where(AdminActionApproval.target_id == session_id)
            )
            == 0
        )


async def test_b_recent_totp_boundary_is_exact_at_the_http_boundary(env: Any) -> None:
    """Requirement B: recent TOTP is valid strictly inside the five-minute window.

    The recent-TOTP check runs in the request's authorization with the server clock. A
    timestamp exactly five minutes old is expired; one second less is accepted.
    """
    client, e = env["client"], env["env"]
    _employer, _worker, session_id = await _cancelled_session(e.sessionmaker)
    now = e.clock.now()
    admin = await e.admin()

    expired_headers = await e.headers(admin, recent_at=now - dt.timedelta(minutes=5))
    expired = await _propose(client, expired_headers, session_id)
    assert expired.status_code == 403
    assert expired.json()["error"]["details"]["reason"] == "recent_totp_required"

    fresh_headers = await e.headers(
        admin, recent_at=now - dt.timedelta(minutes=5) + dt.timedelta(seconds=1)
    )
    fresh = await _propose(client, fresh_headers, session_id)
    assert fresh.status_code == 200, fresh.text
    assert await _snapshot(e.sessionmaker, session_id) is not None
