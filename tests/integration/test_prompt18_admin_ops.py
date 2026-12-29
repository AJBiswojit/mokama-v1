"""Prompt 18 admin console: permission matrix, user/job moderation,
force-close money outcomes with maker-checker, safety blocks/reports,
restricted-session read-only views, audit viewer/CSV, settings editor,
payments-console reuse and the honour-appeal overdue timer.

Drives the real ASGI app over real PostgreSQL/Redis with real admin
(TOTP-enrolled, recent-auth) and user sessions — the same machinery the
Prompt 06/08/17 suites use, not mocked authorization.
"""

from __future__ import annotations

import datetime as dt
import uuid
from base64 import urlsafe_b64encode
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pyotp
import pytest
from app.core.clock import FrozenClock, SystemClock
from app.core.config import Settings
from app.core.security import generate_token, hash_password
from app.core.uow import UnitOfWork
from app.db.models.identity import (
    AdminActionApproval,
    AdminSession,
    AdminUser,
    AuthSession,
    User,
    UserRoleAssignment,
    WorkerProfile,
)
from app.db.models.jobs import Job, JobStatusEvent
from app.db.models.payments import (
    EscrowTranche,
    LedgerEntry,
    LedgerGroup,
    PaymentCapture,
    PaymentOperation,
    ReconciliationItem,
    ReconciliationRun,
)
from app.db.models.trust_ops import (
    AISuggestion,
    AuditLog,
    DataRequest,
    OutboxEvent,
    RiskFlag,
    UserReport,
)
from app.main import create_app
from app.modules.admin_auth.credentials import HashSlots
from app.modules.admin_auth.service import AdminAuth
from app.modules.auth.tokens import issue_access
from app.modules.honour import service as honour_service
from app.modules.honour.events import label_for
from app.modules.reference.seed import run_seed
from app.modules.scheduler.handlers import honour_appeal_overdue
from sqlalchemy import select

from tests.integration.test_disputes import NOW, _raise, _settings, daily_booking, hourly_booking
from tests.integration.test_disputes_admin import _run_handler
from tests.integration.test_honour_api import StubSettings
from tests.integration.test_honour_engine import add_job

pytestmark = pytest.mark.integration

PASSWORD = "stable river marsh canoe"


@dataclass
class OpsEnv:
    settings: Settings
    clock: FrozenClock
    sessions: Any
    client: httpx.AsyncClient
    app: Any

    @property
    def admin_service(self) -> AdminAuth:
        return AdminAuth(self.sessions, self.settings, self.clock, HashSlots())

    async def admin(self, role: str = "super_admin") -> tuple[uuid.UUID, dict[str, str]]:
        actor = uuid.uuid4()
        secret = pyotp.random_base32()
        async with UnitOfWork(self.sessions) as uow:
            admin = AdminUser(
                id=actor,
                email=f"{actor}@example.test",
                full_name="Prompt18 Admin",
                role=role,
                password_hash=hash_password(PASSWORD),
                totp_enabled=True,
                totp_secret_encrypted=self.admin_service.cipher.encrypt(
                    secret, f"admin-totp:{actor}"
                ),
                review_identity_attested=True,
                status="active",
            )
            uow.session.raw.add(admin)
            await uow.session.flush()
            pair = await self.admin_service._issue(uow.session, admin, self.clock.now())
            await uow.session.flush()
            record = await uow.session.raw.get(
                AdminSession, self.admin_service.parse(str(pair["access_token"])).session
            )
            assert record is not None
            record.recent_totp_at = self.clock.now()
        return actor, {"Authorization": f"Bearer {pair['access_token']}"}

    async def user(
        self, roles: tuple[str, ...] = ("worker",), *, status: str = "active"
    ) -> tuple[uuid.UUID, dict[str, str]]:
        user_id = uuid.uuid4()
        session_id = uuid.uuid4()
        now = self.clock.now()
        async with UnitOfWork(self.sessions) as uow:
            uow.session.raw.add(
                User(
                    id=user_id,
                    phone_e164=f"+919{(int.from_bytes(user_id.bytes[:4], 'big') % 10**9):09d}",
                    phone_verified_at=now,
                    language="en",
                    status=status,
                )
            )
            await uow.session.flush()
            for role in roles:
                uow.session.raw.add(
                    UserRoleAssignment(user_id=user_id, role=role, role_status="active")
                )
            uow.session.raw.add(
                AuthSession(
                    id=session_id,
                    user_id=user_id,
                    family_id=uuid.uuid4(),
                    token_hash=f"auth-token-hash:{session_id}",
                    auth_method="otp",
                    issued_at=now,
                    expires_at=now + dt.timedelta(days=1),
                )
            )
        token = issue_access(
            self.settings, user_id=user_id, session_id=session_id, roles=list(roles), now=now
        )
        return user_id, {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def ops_env(
    test_settings: Settings,
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: FrozenClock,
) -> AsyncIterator[OpsEnv]:
    settings = test_settings.model_copy(
        update={
            "admin_jwt_secrets": [generate_token()],
            "jwt_secrets": [generate_token()],
            "identity_encryption_keys": [
                urlsafe_b64encode(uuid.uuid4().bytes + uuid.uuid4().bytes).decode()
            ],
        }
    )
    frozen_clock.set(NOW)
    await run_seed(sessionmaker)
    app = create_app(settings, clock=frozen_clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield OpsEnv(settings, frozen_clock, sessionmaker, client, app)


def idem(headers: dict[str, str]) -> dict[str, str]:
    return {**headers, "Idempotency-Key": uuid.uuid4().hex}


async def _scalar(sessions: Any, stmt: Any) -> Any:
    async with UnitOfWork(sessions) as uow:
        return await uow.session.scalar(stmt)


async def _first(sessions: Any, stmt: Any) -> Any:
    async with UnitOfWork(sessions) as uow:
        row = (await uow.session.execute(stmt)).first()
    return row


async def _all(sessions: Any, stmt: Any) -> list[Any]:
    async with UnitOfWork(sessions) as uow:
        rows = list((await uow.session.execute(stmt)).scalars().all())
    return rows


async def _set_job_status(sessions: Any, job_id: uuid.UUID, status: str) -> None:
    async with UnitOfWork(sessions) as uow:
        job = await uow.session.raw.get_one(Job, job_id)
        job.status = status


# ---------------------------------------------------------------------------
# Dashboard + AI usage
# ---------------------------------------------------------------------------


async def _flush_dashboard_cache(ops_env: OpsEnv) -> None:
    redis_client = ops_env.app.state.redis
    for role in ("support", "moderator", "super_admin"):
        await redis_client.delete(f"mokama:admin:dashboard:v1:{role}")


async def test_dashboard_counts_and_role_gate(ops_env: OpsEnv) -> None:
    await _flush_dashboard_cache(ops_env)
    async with UnitOfWork(ops_env.sessions) as uow:
        uow.session.raw.add(
            AISuggestion(
                feature="dispute_summary",
                input_ref="prompt18-test",
                output={},
                model="test-model",
                cost_estimate_paise=123,
            )
        )
    unauth = await ops_env.client.get("/api/v1/admin/dashboard")
    assert unauth.status_code == 401
    _actor, support = await ops_env.admin("support")
    _mod, moderator = await ops_env.admin("moderator")
    for headers in (support, moderator):
        resp = await ops_env.client.get("/api/v1/admin/dashboard", headers=headers)
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["users_total"] >= 0
        assert payload["queue_sizes"]["reports_open"] == 0
        assert payload["ai_usage_30d"]["cost_paise"] == 123
        assert payload["cache_ttl_seconds"] == 45
    # G8 alias serves the same surface.
    alias = await ops_env.client.get("/api/v1/admin/stats", headers=support)
    assert alias.status_code == 200
    usage = await ops_env.client.get("/api/v1/admin/ai/usage", headers=moderator)
    assert usage.status_code == 200
    assert usage.json()["total_cost_paise"] == 123
    support_usage = await ops_env.client.get("/api/v1/admin/ai/usage", headers=support)
    assert support_usage.status_code == 403  # AI console is moderator+ (G8)


# ---------------------------------------------------------------------------
# Permission matrix (allowed/denied per role across new admin endpoints)
# ---------------------------------------------------------------------------


async def test_permission_matrix_denials(ops_env: OpsEnv) -> None:
    target_id, _target_headers = await ops_env.user()
    job_id = uuid.uuid4()
    employer_id, _e = await ops_env.user(roles=("employer",))
    await add_job(ops_env.sessions, job_id=job_id, employer_id=employer_id)
    async with UnitOfWork(ops_env.sessions) as uow:
        flag = RiskFlag(user_id=target_id, flag_type="rapid_cancellations", score=10, status="open")
        request_row = DataRequest(user_id=target_id, request_type="export", status="requested")
        uow.session.raw.add_all([flag, request_row])
        await uow.session.flush()
        flag_id, request_id = flag.id, request_row.id

    _s, support = await ops_env.admin("support")
    _m, moderator = await ops_env.admin("moderator")
    _sa, super_admin = await ops_env.admin("super_admin")
    reason = {"reason": "matrix check"}
    denied_cases = [
        # support: read-only operations roles
        ("post", f"/api/v1/admin/users/{target_id}/suspend", support, reason),
        ("post", f"/api/v1/admin/users/{target_id}/restore", support, reason),
        ("post", f"/api/v1/admin/jobs/{job_id}/hide", support, reason),
        ("post", f"/api/v1/admin/jobs/{job_id}/force-close", support, {"reason": "x"}),
        ("post", f"/api/v1/admin/risk-flags/{flag_id}/review", support, {"status": "dismissed"}),
        (
            "post",
            f"/api/v1/admin/data-requests/{request_id}/update",
            support,
            {"status": "completed"},
        ),
        ("get", "/api/v1/admin/audit-log", support, None),
        ("get", "/api/v1/admin/audit-log.csv", support, None),
        # moderator: super_admin-only surfaces stay denied
        ("get", "/api/v1/admin/audit-log", moderator, None),
        ("get", "/api/v1/admin/audit-log.csv", moderator, None),
        (
            "post",
            f"/api/v1/admin/data-requests/{request_id}/update",
            moderator,
            {"status": "completed"},
        ),
        ("post", f"/api/v1/admin/users/{target_id}/delete", moderator, reason),
    ]
    for method, path, headers, body in denied_cases:
        call = getattr(ops_env.client, method)
        if method == "post":
            resp = await call(path, headers=idem(headers), json=body)
        else:
            resp = await call(path, headers=idem(headers))
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text)

    # super_admin reaches the audit surface; moderator reaches moderation reads.
    assert (
        await ops_env.client.get("/api/v1/admin/audit-log", headers=super_admin)
    ).status_code == 200
    assert (await ops_env.client.get("/api/v1/admin/users", headers=moderator)).status_code == 200
    assert (await ops_env.client.get("/api/v1/admin/jobs", headers=support)).status_code == 200
    assert (
        await ops_env.client.get("/api/v1/admin/risk-flags", headers=support)
    ).status_code == 200


# ---------------------------------------------------------------------------
# User lifecycle: suspend/restore/delete
# ---------------------------------------------------------------------------


async def test_user_suspend_restore_delete_lifecycle(ops_env: OpsEnv) -> None:
    target_id, _h = await ops_env.user()
    _m, moderator = await ops_env.admin("moderator")
    _sa, super_admin = await ops_env.admin("super_admin")

    suspended = await ops_env.client.post(
        f"/api/v1/admin/users/{target_id}/suspend",
        headers=idem(moderator),
        json={"reason": "policy_violation"},
    )
    assert suspended.status_code == 200, suspended.text
    assert suspended.json()["status"] == "suspended"
    status = await _scalar(ops_env.sessions, select(User.status).where(User.id == target_id))
    assert status == "suspended"
    revoked = await _scalar(
        ops_env.sessions,
        select(AuthSession.revoked_at).where(AuthSession.user_id == target_id),
    )
    assert revoked is not None  # every live session revoked on suspension
    assert (
        await _scalar(
            ops_env.sessions,
            select(AuditLog.id).where(AuditLog.action == "admin.user_suspended"),
        )
        is not None
    )
    assert (
        await _scalar(
            ops_env.sessions,
            select(OutboxEvent.id).where(OutboxEvent.event_type == "account.suspended"),
        )
        is not None
    )

    again = await ops_env.client.post(
        f"/api/v1/admin/users/{target_id}/suspend",
        headers=idem(moderator),
        json={"reason": "policy_violation"},
    )
    assert again.status_code == 409

    restored = await ops_env.client.post(
        f"/api/v1/admin/users/{target_id}/restore",
        headers=idem(moderator),
        json={"reason": "appeal_accepted"},
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["status"] == "active"  # active role assignment present

    deleted = await ops_env.client.post(
        f"/api/v1/admin/users/{target_id}/delete",
        headers=idem(super_admin),
        json={"reason": "account_closure"},
    )
    assert deleted.status_code == 200, deleted.text
    row = await _first(
        ops_env.sessions,
        select(User.status, User.deleted_at).where(User.id == target_id),
    )
    assert row[0] == "deleted" and row[1] is not None


async def test_user_delete_blocked_with_pending_money(ops_env: OpsEnv) -> None:
    booking = await daily_booking(ops_env.sessions, ops_env.clock)
    _sa, super_admin = await ops_env.admin("super_admin")
    resp = await ops_env.client.post(
        f"/api/v1/admin/users/{booking['worker']}/delete",
        headers=idem(super_admin),
        json={"reason": "closure"},
    )
    assert resp.status_code == 409, resp.text
    details = resp.json()["error"]["details"]
    assert details["reason"] == "closure_blocked"
    categories = {b["category"] for b in details["blockers"]}
    assert "escrow_principal_held" in categories
    assert "assignment_live" in categories


async def test_user_list_and_detail_are_masked_and_audited(ops_env: OpsEnv) -> None:
    target_id, _h = await ops_env.user()
    _s, support = await ops_env.admin("support")
    listing = await ops_env.client.get(
        f"/api/v1/admin/users?phone_suffix={target_id.hex[:0] or ''}4", headers=support
    )
    # phone suffix search exercised below with the real suffix instead.
    async with UnitOfWork(ops_env.sessions) as uow:
        phone = await uow.session.scalar(select(User.phone_e164).where(User.id == target_id))
    listing = await ops_env.client.get(
        f"/api/v1/admin/users?phone_suffix={phone[-4:]}", headers=support
    )
    assert listing.status_code == 200
    items = listing.json()["items"]
    assert any(i["id"] == str(target_id) for i in items)
    assert all(
        i["phone_masked"].endswith(phone[-4:]) and phone not in i["phone_masked"] for i in items
    )

    detail = await ops_env.client.get(f"/api/v1/admin/users/{target_id}", headers=support)
    assert detail.status_code == 200, detail.text
    payload = detail.json()
    assert payload["id"] == str(target_id)
    assert "roles" in payload and "risk_flags" in payload
    assert (
        await _scalar(
            ops_env.sessions,
            select(AuditLog.id).where(AuditLog.action == "admin.user_detail_read"),
        )
        is not None
    )


# ---------------------------------------------------------------------------
# Jobs: hide/unhide, force-close
# ---------------------------------------------------------------------------


async def test_job_hide_unhide_admin_toggle(ops_env: OpsEnv) -> None:
    job_id = uuid.uuid4()
    employer_id, _e = await ops_env.user(roles=("employer",))
    await add_job(ops_env.sessions, job_id=job_id, employer_id=employer_id)
    _m, moderator = await ops_env.admin("moderator")

    hidden = await ops_env.client.post(
        f"/api/v1/admin/jobs/{job_id}/hide",
        headers=idem(moderator),
        json={"reason": "spam_listing"},
    )
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["is_hidden"] is True
    listed = await ops_env.client.get("/api/v1/admin/jobs?is_hidden=true", headers=moderator)
    assert any(j["id"] == str(job_id) for j in listed.json()["items"])

    shown = await ops_env.client.post(
        f"/api/v1/admin/jobs/{job_id}/unhide", headers=idem(moderator), json={"reason": "restored"}
    )
    assert shown.status_code == 200
    assert shown.json()["is_hidden"] is False


async def _booked_job(ops_env: OpsEnv, **kwargs: Any) -> dict[str, Any]:
    booking = await daily_booking(ops_env.sessions, ops_env.clock, **kwargs)
    await _set_job_status(ops_env.sessions, booking["job"], "BOOKED")
    return booking


async def _operations(ops_env: OpsEnv, tranche_ids: list[uuid.UUID]) -> list[PaymentOperation]:
    return await _all(
        ops_env.sessions,
        select(PaymentOperation).where(PaymentOperation.tranche_id.in_(tranche_ids)),
    )


async def test_force_close_policy_settlement_below_threshold(ops_env: OpsEnv) -> None:
    # Corrective gate §3: below-threshold immediate execution of positive
    # exposure is super_admin-only (a moderator maker routes to checker).
    booking = await _booked_job(ops_env, wage=60_000, capture=60_000)
    _m, moderator = await ops_env.admin("super_admin")
    resp = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close",
        headers=idem(moderator),
        json={"reason": "employer_unreachable", "settlement_mode": "policy"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["state"] == "executed" and payload["requires_approval"] is False
    assert payload["exposure_paise"] == 15_000  # E9 late compensation 25% of 60_000
    ops = await _operations(ops_env, booking["tranches"])
    by_kind = {o.kind: int(o.requested_amount_paise) for o in ops}
    assert by_kind.get("RELEASE") == 15_000
    assert by_kind.get("REFUND") == 45_000
    job = await _first(
        ops_env.sessions,
        select(Job.status, Job.cancelled_by).where(Job.id == booking["job"]),
    )
    assert tuple(job) == ("CANCELLED", "admin")
    event = await _first(
        ops_env.sessions,
        select(JobStatusEvent.actor_type, JobStatusEvent.occurrence_key).where(
            JobStatusEvent.job_id == booking["job"]
        ),
    )
    assert event[0] == "admin"
    assert "admin_force_close" in event[1]


async def test_force_close_refund_all_refused_on_protected_guarantee(
    ops_env: OpsEnv,
) -> None:
    # Corrective gate §2/E-3 (replaces the delivered earned-only refund_all
    # expectation): the same late-cancel facts carry a 15_000 policy
    # guarantee above the 0 earned entitlement, so refund_all conflicts
    # and is refused with a structured breakdown — nothing settles.
    booking = await _booked_job(ops_env, wage=60_000, capture=60_000)
    _m, moderator = await ops_env.admin("moderator")
    resp = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close",
        headers=idem(moderator),
        json={"reason": "fraud_suspected", "settlement_mode": "refund_all"},
    )
    assert resp.status_code == 409, resp.text
    details = resp.json()["error"]["details"]
    assert details["reason"] == "refund_all_conflicts_with_protected_entitlement"
    row = details["settlement_breakdown"][0]
    assert row["earned_paise"] == 0
    assert row["guarantee_paise"] == 15_000
    assert row["protected_paise"] == 15_000
    assert row["available_paise"] == 60_000
    assert row["worker_entitlement_paise"] == 15_000
    assert row["max_refundable_paise"] == 45_000
    assert await _operations(ops_env, booking["tranches"]) == []
    job_status = await _scalar(ops_env.sessions, select(Job.status).where(Job.id == booking["job"]))
    assert job_status == "BOOKED"


async def test_force_close_above_threshold_maker_checker(ops_env: OpsEnv) -> None:
    # 25% of 3_000_000 = 750_000 > the seeded 500_000 maker-checker threshold.
    booking = await _booked_job(ops_env, wage=3_000_000, capture=3_000_000)
    _a, maker = await ops_env.admin("moderator")
    # §3: positive-exposure dispositions are super_admin-only.
    _b, checker = await ops_env.admin("super_admin")
    body = {"reason": "site_closed_by_authority", "settlement_mode": "policy"}

    proposed = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close", headers=idem(maker), json=body
    )
    assert proposed.status_code == 200, proposed.text
    payload = proposed.json()
    assert payload["state"] == "pending" and payload["requires_approval"] is True
    assert payload["exposure_paise"] == 750_000
    approval_id = payload["approval_id"]
    # Nothing settled while the checker gate is pending.
    assert await _operations(ops_env, booking["tranches"]) == []
    job_status = await _scalar(ops_env.sessions, select(Job.status).where(Job.id == booking["job"]))
    assert job_status == "BOOKED"

    # The maker cannot approve (or execute) their own proposal.
    self_approve = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close/approvals/{approval_id}/approve",
        headers=idem(maker),
        json=body,
    )
    assert self_approve.status_code == 403, self_approve.text

    approved = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close/approvals/{approval_id}/approve",
        headers=idem(checker),
        json=body,
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["state"] == "approved"

    self_execute = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close/approvals/{approval_id}/execute",
        headers=idem(maker),
        json=body,
    )
    assert self_execute.status_code == 403, self_execute.text

    executed = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close/approvals/{approval_id}/execute",
        headers=idem(checker),
        json=body,
    )
    assert executed.status_code == 200, executed.text
    assert executed.json()["state"] == "executed"
    ops = await _operations(ops_env, booking["tranches"])
    releases = [o for o in ops if o.kind == "RELEASE"]
    assert len(releases) == 1 and int(releases[0].requested_amount_paise) == 750_000
    job_status = await _scalar(ops_env.sessions, select(Job.status).where(Job.id == booking["job"]))
    assert job_status == "CANCELLED"


async def test_force_close_checker_rejection_changes_nothing(ops_env: OpsEnv) -> None:
    booking = await _booked_job(ops_env, wage=3_000_000, capture=3_000_000)
    _a, maker = await ops_env.admin("moderator")
    _b, checker = await ops_env.admin("super_admin")  # §3: super_admin-only
    body = {"reason": "under_review", "settlement_mode": "policy"}
    proposed = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close", headers=idem(maker), json=body
    )
    approval_id = proposed.json()["approval_id"]
    rejected = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close/approvals/{approval_id}/reject",
        headers=idem(checker),
        json=body,
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["state"] == "rejected"
    assert await _operations(ops_env, booking["tranches"]) == []
    job_status = await _scalar(ops_env.sessions, select(Job.status).where(Job.id == booking["job"]))
    assert job_status == "BOOKED"


# ---------------------------------------------------------------------------
# Corrective gate §2/§3: protected-entitlement refund refusal, the mandatory
# 80_000/10_000/20_000/60_000 example, 12h boundaries, RECORD_ONLY parity and
# super_admin-only financial force-close authority.
# ---------------------------------------------------------------------------


async def test_force_close_refund_all_early_no_conflict_executes(ops_env: OpsEnv) -> None:
    """Early cancel: no guarantee, nothing earned — refund_all is clean.

    Also proves the §3 zero-exposure moderator path executes immediately.
    """
    booking = await _booked_job(ops_env, wage=60_000, capture=60_000)
    # Factory start is NOW-26h, so the free window opens at NOW-38h.
    ops_env.clock.set(NOW - dt.timedelta(hours=39))
    _m, moderator = await ops_env.admin("moderator")
    resp = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close",
        headers=idem(moderator),
        json={"reason": "listing_duplicate", "settlement_mode": "refund_all"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["state"] == "executed" and payload["exposure_paise"] == 0
    ops = await _operations(ops_env, booking["tranches"])
    assert [(o.kind, int(o.requested_amount_paise)) for o in ops] == [("REFUND", 60_000)]


async def _hourly_booked(ops_env: OpsEnv, **kwargs: Any) -> dict[str, Any]:
    booking = await hourly_booking(ops_env.sessions, ops_env.clock, **kwargs)
    await _set_job_status(ops_env.sessions, booking["job"], "BOOKED")
    return booking


async def test_force_close_mandatory_example_policy_and_refund_all_refusal(
    ops_env: OpsEnv,
) -> None:
    """Gate §2 mandatory example over an 80_000 hourly capture: 10_000
    earned, 20_000 late guarantee (25%), 60_000 refundable under policy;
    refund_all conflicts because the guarantee exceeds earned."""
    booking = await _hourly_booked(ops_env, rate=20_000, payable_minutes=30, max_minutes=240)
    _s, super_admin = await ops_env.admin("super_admin")
    resp = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close",
        headers=idem(super_admin),
        json={"reason": "site_closed", "settlement_mode": "policy"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["state"] == "executed"
    assert payload["exposure_paise"] == 20_000
    ops = await _operations(ops_env, booking["tranches"])
    by_kind: dict[str, int] = {}
    for o in ops:
        by_kind[o.kind] = by_kind.get(o.kind, 0) + int(o.requested_amount_paise)
    assert by_kind == {"RELEASE": 20_000, "REFUND": 60_000}

    booking2 = await _hourly_booked(ops_env, rate=20_000, payable_minutes=30, max_minutes=240)
    refused = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking2['job']}/force-close",
        headers=idem(super_admin),
        json={"reason": "site_closed", "settlement_mode": "refund_all"},
    )
    assert refused.status_code == 409, refused.text
    details = refused.json()["error"]["details"]
    assert details["reason"] == "refund_all_conflicts_with_protected_entitlement"
    row = details["settlement_breakdown"][0]
    assert row["earned_paise"] == 10_000
    assert row["guarantee_paise"] == 20_000
    assert row["protected_paise"] == 20_000
    assert row["available_paise"] == 80_000
    assert row["worker_entitlement_paise"] == 20_000
    assert row["max_refundable_paise"] == 60_000
    assert await _operations(ops_env, booking2["tranches"]) == []
    approvals = await _all(
        ops_env.sessions,
        select(AdminActionApproval).where(AdminActionApproval.target_id == booking2["job"]),
    )
    assert approvals == []  # refusal precedes any approval persistence
    job_status = await _scalar(
        ops_env.sessions, select(Job.status).where(Job.id == booking2["job"])
    )
    assert job_status == "BOOKED"


async def test_force_close_refund_all_allowed_when_earned_covers_guarantee(
    ops_env: OpsEnv,
) -> None:
    """Earned 30_000 ≥ guarantee 20_000: refund_all pays earned only."""
    booking = await _hourly_booked(ops_env, rate=20_000, payable_minutes=90, max_minutes=240)
    _s, super_admin = await ops_env.admin("super_admin")
    resp = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close",
        headers=idem(super_admin),
        json={"reason": "fraud_suspected", "settlement_mode": "refund_all"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["state"] == "executed" and payload["exposure_paise"] == 30_000
    ops = await _operations(ops_env, booking["tranches"])
    by_kind: dict[str, int] = {}
    for o in ops:
        by_kind[o.kind] = by_kind.get(o.kind, 0) + int(o.requested_amount_paise)
    assert by_kind == {"RELEASE": 30_000, "REFUND": 50_000}


async def test_force_close_twelve_hour_boundary(ops_env: OpsEnv) -> None:
    """§2: the late-compensation window opens exactly at start-12h."""
    boundary = NOW - dt.timedelta(hours=38)  # factory start is NOW-26h
    cases = [
        (boundary - dt.timedelta(seconds=1), 0, {"REFUND": 80_000}),
        (boundary, 20_000, {"RELEASE": 20_000, "REFUND": 60_000}),
        (boundary + dt.timedelta(seconds=1), 20_000, {"RELEASE": 20_000, "REFUND": 60_000}),
    ]
    for instant, exposure_paise, expected_ops in cases:
        booking = await _booked_job(ops_env, wage=80_000, capture=80_000)
        ops_env.clock.set(instant)
        _s, super_admin = await ops_env.admin("super_admin")
        resp = await ops_env.client.post(
            f"/api/v1/admin/jobs/{booking['job']}/force-close",
            headers=idem(super_admin),
            json={"reason": "boundary_probe", "settlement_mode": "policy"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["exposure_paise"] == exposure_paise
        ops = await _operations(ops_env, booking["tranches"])
        by_kind = {o.kind: int(o.requested_amount_paise) for o in ops}
        assert by_kind == expected_ops


async def test_moderator_positive_exposure_requires_super_admin_checker(
    ops_env: OpsEnv,
) -> None:
    """§3: below-threshold positive exposure never executes by a moderator;
    only a super_admin checks and executes it."""
    booking = await _booked_job(ops_env, wage=60_000, capture=60_000)
    _a, maker = await ops_env.admin("moderator")
    _b, other_moderator = await ops_env.admin("moderator")
    _c, super_admin = await ops_env.admin("super_admin")
    body = {"reason": "employer_unreachable", "settlement_mode": "policy"}

    proposed = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close", headers=idem(maker), json=body
    )
    assert proposed.status_code == 200, proposed.text
    payload = proposed.json()
    assert payload["state"] == "pending" and payload["requires_approval"] is True
    assert payload["exposure_paise"] == 15_000
    approval_id = payload["approval_id"]
    assert await _operations(ops_env, booking["tranches"]) == []

    for action in ("approve", "reject"):
        denied = await ops_env.client.post(
            f"/api/v1/admin/jobs/{booking['job']}/force-close/approvals/{approval_id}/{action}",
            headers=idem(other_moderator),
            json=body,
        )
        assert denied.status_code == 403, (action, denied.text)

    approved = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close/approvals/{approval_id}/approve",
        headers=idem(super_admin),
        json=body,
    )
    assert approved.status_code == 200, approved.text

    mod_execute = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close/approvals/{approval_id}/execute",
        headers=idem(other_moderator),
        json=body,
    )
    assert mod_execute.status_code == 403, mod_execute.text

    executed = await ops_env.client.post(
        f"/api/v1/admin/jobs/{booking['job']}/force-close/approvals/{approval_id}/execute",
        headers=idem(super_admin),
        json=body,
    )
    assert executed.status_code == 200, executed.text
    ops = await _operations(ops_env, booking["tranches"])
    by_kind = {o.kind: int(o.requested_amount_paise) for o in ops}
    assert by_kind == {"RELEASE": 15_000, "REFUND": 45_000}


async def test_force_close_record_only_policy_supplement_and_refund_all_refusal(
    ops_env: OpsEnv,
) -> None:
    """§2 RECORD_ONLY parity: the guarantee above the agreed obligation is
    a supplement under policy and a structured refusal under refund_all."""
    from app.modules.work import hourly_lifecycle

    from tests.integration.test_work_hourly_cancellation_policy import (
        _clock_out,
        _records_of,
        _trusted_arrival,
    )
    from tests.integration.test_work_hourly_execution import START, _seed_hourly, _settings

    employer, _worker, job_id, session_id = await _seed_hourly(ops_env.sessions)
    await _trusted_arrival(ops_env.sessions, session_id, at=START)
    await _clock_out(ops_env.sessions, session_id, START + dt.timedelta(minutes=60))
    async with UnitOfWork(ops_env.sessions) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=61),
            settings=_settings(),
        )
    ops_env.clock.set(START + dt.timedelta(hours=2))
    _s, super_admin = await ops_env.admin("super_admin")

    refused = await ops_env.client.post(
        f"/api/v1/admin/jobs/{job_id}/force-close",
        headers=idem(super_admin),
        json={"reason": "site_closed", "settlement_mode": "refund_all"},
    )
    assert refused.status_code == 409, refused.text
    row = refused.json()["error"]["details"]["settlement_breakdown"][0]
    assert row["earned_paise"] == 10_000
    assert row["guarantee_paise"] == 20_000
    assert row["protected_paise"] == 20_000
    assert row["existing_agreed_paise"] == 10_000
    assert len(await _records_of(ops_env.sessions, session_id)) == 1

    executed = await ops_env.client.post(
        f"/api/v1/admin/jobs/{job_id}/force-close",
        headers=idem(super_admin),
        json={"reason": "site_closed", "settlement_mode": "policy"},
    )
    assert executed.status_code == 200, executed.text
    assert executed.json()["exposure_paise"] == 20_000
    records = await _records_of(ops_env.sessions, session_id)
    assert [r.kind for r in records] == ["primary", "cancellation_supplement"]
    assert records[1].balance_paise == 10_000
    job_status = await _scalar(ops_env.sessions, select(Job.status).where(Job.id == job_id))
    assert job_status == "CANCELLED"


# ---------------------------------------------------------------------------
# Safety: blocks + reports over HTTP
# ---------------------------------------------------------------------------


async def test_safety_blocks_reports_and_urgent_alert(ops_env: OpsEnv) -> None:
    user_a, headers_a = await ops_env.user()
    user_b, headers_b = await ops_env.user()

    self_block = await ops_env.client.post(f"/api/v1/me/blocks/{user_a}", headers=headers_a)
    assert self_block.status_code == 422, self_block.text

    blocked = await ops_env.client.post(f"/api/v1/me/blocks/{user_b}", headers=headers_a)
    assert blocked.status_code == 201, blocked.text
    replay = await ops_env.client.post(f"/api/v1/me/blocks/{user_b}", headers=headers_a)
    assert replay.status_code == 201
    assert replay.json()["id"] == blocked.json()["id"]  # idempotent active pair

    listing = await ops_env.client.get("/api/v1/me/blocks", headers=headers_a)
    assert [i["subject_user_id"] for i in listing.json()["items"]] == [str(user_b)]

    both_scopes = await ops_env.client.post(
        "/api/v1/reports",
        headers=headers_a,
        json={
            "subject_user_id": str(user_b),
            "category": "harassment",
            "job_id": str(uuid.uuid4()),
            "assignment_id": str(uuid.uuid4()),
        },
    )
    assert both_scopes.status_code == 422, both_scopes.text

    report = await ops_env.client.post(
        "/api/v1/reports",
        headers=headers_a,
        json={"subject_user_id": str(user_b), "category": "unsafe_workplace", "reason": "no shade"},
    )
    assert report.status_code == 201, report.text
    assert (
        await _scalar(
            ops_env.sessions,
            select(AuditLog.id).where(AuditLog.action == "user_report.urgent"),
        )
        is not None
    )  # urgent category routed to support immediately (M6)
    mine = await ops_env.client.get("/api/v1/me/reports", headers=headers_a)
    assert any(r["id"] == report.json()["id"] for r in mine.json()["items"])

    unblocked = await ops_env.client.delete(f"/api/v1/me/blocks/{user_b}", headers=headers_a)
    assert unblocked.status_code == 200, unblocked.text
    assert unblocked.json()["unblocked_at"] is not None
    assert (await ops_env.client.get("/api/v1/me/blocks", headers=headers_a)).json()["items"] == []
    assert (
        await ops_env.client.delete(f"/api/v1/me/blocks/{user_b}", headers=headers_a)
    ).status_code == 404

    # Admin queue + decision.
    _m, moderator = await ops_env.admin("moderator")
    queue = await ops_env.client.get("/api/v1/admin/reports?status=open", headers=moderator)
    assert queue.status_code == 200
    assert any(r["id"] == report.json()["id"] for r in queue.json()["items"])
    resolved = await ops_env.client.post(
        f"/api/v1/admin/reports/{report.json()['id']}/resolve",
        headers=idem(moderator),
        json={"status": "resolved", "reason": "site_inspected"},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "resolved"
    _ = headers_b


async def test_suspended_user_reports_but_cannot_mutate_marketplace(ops_env: OpsEnv) -> None:
    user_a, headers_a = await ops_env.user()
    user_b, _headers_b = await ops_env.user()
    async with UnitOfWork(ops_env.sessions) as uow:
        user = await uow.session.raw.get_one(User, user_a)
        user.status = "suspended"  # session deliberately left live (OD-8)
    # Restricted path: reporting still works for a suspended account.
    report = await ops_env.client.post(
        "/api/v1/reports",
        headers=headers_a,
        json={"subject_user_id": str(user_b), "category": "non_payment"},
    )
    assert report.status_code == 201, report.text
    # Full Current path: marketplace mutation is refused (401 invalid credentials).
    block = await ops_env.client.post(f"/api/v1/me/blocks/{user_b}", headers=headers_a)
    assert block.status_code == 401, block.text


async def test_restricted_workday_and_session_read_only_views(ops_env: OpsEnv) -> None:
    booking = await _booked_job(ops_env)
    hourly = await hourly_booking(ops_env.sessions, ops_env.clock)
    worker_id = booking["worker"]
    # Worker token over a live session (created post-suspension for OD-8 shape).
    async with UnitOfWork(ops_env.sessions) as uow:
        user = await uow.session.raw.get_one(User, worker_id)
        user.status = "suspended"
        session_id = uuid.uuid4()
        uow.session.raw.add(
            AuthSession(
                id=session_id,
                user_id=worker_id,
                family_id=uuid.uuid4(),
                token_hash=f"auth-token-hash:{session_id}",
                auth_method="otp",
                issued_at=NOW,
                expires_at=NOW + dt.timedelta(days=1),
            )
        )
    token = issue_access(
        ops_env.settings, user_id=worker_id, session_id=session_id, roles=["worker"], now=NOW
    )
    headers = {"Authorization": f"Bearer {token}"}
    day = await ops_env.client.get(f"/api/v1/work-days/{booking['days'][0]}", headers=headers)
    assert day.status_code == 200, day.text  # restricted read-only view (D-18-C)
    # Hourly session of a *different* booking is not theirs: party check hides it.
    other = await ops_env.client.get(f"/api/v1/sessions/{hourly['session']}", headers=headers)
    assert other.status_code == 404
    # Mutation stays on Current: suspended token is refused.
    finish = await ops_env.client.post(
        f"/api/v1/work-days/{booking['days'][0]}/finish",
        headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
        json={},
    )
    assert finish.status_code == 401, finish.text


# ---------------------------------------------------------------------------
# Risk flags, data requests, audit, settings, payments reuse
# ---------------------------------------------------------------------------


async def test_risk_flag_review_escalate_and_separate_suspension(ops_env: OpsEnv) -> None:
    """E-5 Option B: escalation persists the explicit escalated status with
    reviewer/reason/audit and never suspends by itself; suspension is the
    separate authorized action linked afterwards."""
    user_id, _h = await ops_env.user()
    _m, moderator = await ops_env.admin("moderator")
    async with UnitOfWork(ops_env.sessions) as uow:
        first = RiskFlag(user_id=user_id, flag_type="rapid_cancellations", score=40, status="open")
        second = RiskFlag(
            user_id=user_id, flag_type="suspicious_otp_pattern", score=90, status="open"
        )
        uow.session.raw.add_all([first, second])
        await uow.session.flush()
        first_id, second_id = first.id, second.id

    # Mandatory reason: a decision without one is refused (422).
    no_reason = await ops_env.client.post(
        f"/api/v1/admin/risk-flags/{first_id}/review",
        headers=idem(moderator),
        json={"status": "dismissed"},
    )
    assert no_reason.status_code == 422, no_reason.text

    dismissed = await ops_env.client.post(
        f"/api/v1/admin/risk-flags/{first_id}/review",
        headers=idem(moderator),
        json={"status": "dismissed", "reason": "pattern_explained_by_shared_device"},
    )
    assert dismissed.status_code == 200, dismissed.text
    assert dismissed.json()["status"] == "dismissed"
    assert dismissed.json()["reviewed_by"] is not None
    assert dismissed.json()["reviewed_at"] is not None

    # A dismissed flag cannot be escalated afterwards.
    late = await ops_env.client.post(
        f"/api/v1/admin/risk-flags/{first_id}/escalate",
        headers=idem(moderator),
        json={"reason": "reconsidered"},
    )
    assert late.status_code == 409

    escalated = await ops_env.client.post(
        f"/api/v1/admin/risk-flags/{second_id}/escalate",
        headers=idem(moderator),
        json={"reason": "coordinated_fraud_pattern"},
    )
    assert escalated.status_code == 200, escalated.text
    payload = escalated.json()
    assert payload["status"] == "escalated" and payload["previous_status"] == "open"
    # Option B: escalation alone changes no account, honour or money state.
    assert (
        await _scalar(ops_env.sessions, select(User.status).where(User.id == user_id)) == "active"
    )
    row = await _first(
        ops_env.sessions,
        select(RiskFlag.status, RiskFlag.reviewed_by).where(RiskFlag.id == second_id),
    )
    assert row[0] == "escalated" and row[1] is not None
    assert (
        await _scalar(
            ops_env.sessions,
            select(AuditLog.action).where(AuditLog.action == "admin.risk_flag_escalated"),
        )
        == "admin.risk_flag_escalated"
    )

    # Reviewed -> escalated is also a legal transition.
    async with UnitOfWork(ops_env.sessions) as uow:
        third = RiskFlag(user_id=user_id, flag_type="duplicate_document", score=55, status="open")
        uow.session.raw.add(third)
        await uow.session.flush()
        third_id = third.id
    reviewed = await ops_env.client.post(
        f"/api/v1/admin/risk-flags/{third_id}/review",
        headers=idem(moderator),
        json={"status": "reviewed", "reason": "evidence_reviewed"},
    )
    assert reviewed.status_code == 200, reviewed.text
    escalated2 = await ops_env.client.post(
        f"/api/v1/admin/risk-flags/{third_id}/escalate",
        headers=idem(moderator),
        json={"reason": "requires_suspension_decision"},
    )
    assert escalated2.status_code == 200, escalated2.text
    assert escalated2.json()["previous_status"] == "reviewed"

    # The linked, separately authorized suspension action still works.
    suspended = await ops_env.client.post(
        f"/api/v1/admin/users/{user_id}/suspend",
        headers=idem(moderator),
        json={"reason": "escalated_risk_outcome"},
    )
    assert suspended.status_code == 200, suspended.text
    assert (
        await _scalar(ops_env.sessions, select(User.status).where(User.id == user_id))
        == "suspended"
    )


async def test_data_requests_queue_super_admin_update(ops_env: OpsEnv) -> None:
    user_id, _h = await ops_env.user()
    async with UnitOfWork(ops_env.sessions) as uow:
        row = DataRequest(user_id=user_id, request_type="export", status="requested")
        uow.session.raw.add(row)
        await uow.session.flush()
        request_id = row.id
    _s, support = await ops_env.admin("support")
    _sa, super_admin = await ops_env.admin("super_admin")
    listing = await ops_env.client.get("/api/v1/admin/data-requests", headers=support)
    assert listing.status_code == 200
    assert any(r["id"] == str(request_id) for r in listing.json()["items"])
    updated = await ops_env.client.post(
        f"/api/v1/admin/data-requests/{request_id}/update",
        headers=idem(super_admin),
        json={"status": "completed", "notes": "export_delivered"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["completed_at"] is not None


async def test_audit_log_viewer_and_csv_export(ops_env: OpsEnv) -> None:
    job_id = uuid.uuid4()
    employer_id, _e = await ops_env.user(roles=("employer",))
    await add_job(ops_env.sessions, job_id=job_id, employer_id=employer_id)
    _m, moderator = await ops_env.admin("moderator")
    _sa, super_admin = await ops_env.admin("super_admin")
    hide = await ops_env.client.post(
        f"/api/v1/admin/jobs/{job_id}/hide", headers=idem(moderator), json={"reason": "spam"}
    )
    assert hide.status_code == 200
    async with UnitOfWork(ops_env.sessions) as uow:
        uow.session.raw.add(
            AuditLog(
                actor_type="system",
                actor_id=None,
                action="probe.formula",
                entity_type="probe",
                entity_id=job_id,
                reason="=cmd|calc",
                created_at=NOW,
            )
        )

    listing = await ops_env.client.get(
        f"/api/v1/admin/audit-log?entity_type=job&entity_id={job_id}", headers=super_admin
    )
    assert listing.status_code == 200, listing.text
    actions = {i["action"] for i in listing.json()["items"]}
    assert "admin.job_hidden" in actions

    # §13: export requires a recorded reason (validated after authz).
    unreasoned = await ops_env.client.get("/api/v1/admin/audit-log.csv", headers=super_admin)
    assert unreasoned.status_code == 422, unreasoned.text

    csv_resp = await ops_env.client.get(
        "/api/v1/admin/audit-log.csv?reason=forensic_review", headers=super_admin
    )
    assert csv_resp.status_code == 200, csv_resp.text
    assert csv_resp.headers["content-type"].startswith("text/csv")
    assert "admin.job_hidden" in csv_resp.text
    assert "'=cmd|calc" in csv_resp.text  # formula-injection guard
    # Column whitelist: snapshots never leave in CSV form.
    header = csv_resp.text.splitlines()[0]
    assert (
        header == "id,created_at,actor_type,actor_id,action,entity_type,entity_id,reason,request_id"
    )
    exported = await _scalar(
        ops_env.sessions,
        select(AuditLog.id).where(AuditLog.action == "admin.audit_log_exported"),
    )
    assert exported is not None  # the export itself is audited


async def test_settings_editor_typed_ranges_validation_and_audit(ops_env: OpsEnv) -> None:
    # admin_write_setting validates recency against database time (0008), so
    # this test runs on a real-now frozen clock like test_admin_security.
    ops_env.clock.set(SystemClock().now())
    _m, moderator = await ops_env.admin("moderator")
    _sa, super_admin = await ops_env.admin("super_admin")
    listing = await ops_env.client.get("/api/v1/admin/settings", headers=super_admin)
    assert listing.status_code == 200, listing.text
    ttl = next(i for i in listing.json()["items"] if i["key"] == "REQUEST_TTL_SECONDS")
    assert ttl["editable"] is True
    assert ttl["kind"] == "int" and ttl["minimum"] == 60 and ttl["maximum"] == 604800
    current = int(ttl["value"])

    denied = await ops_env.client.put(
        "/api/v1/admin/settings/REQUEST_TTL_SECONDS",
        headers=idem(moderator),
        json={"value": current + 60, "reason_code": "ops_tuning"},
    )
    assert denied.status_code == 403, denied.text

    invalid = await ops_env.client.put(
        "/api/v1/admin/settings/REQUEST_TTL_SECONDS",
        headers=idem(super_admin),
        json={"value": 59, "reason_code": "ops_tuning"},
    )
    assert invalid.status_code in (400, 422), invalid.text

    updated = await ops_env.client.put(
        "/api/v1/admin/settings/REQUEST_TTL_SECONDS",
        headers=idem(super_admin),
        json={"value": current + 60, "reason_code": "ops_tuning"},
    )
    assert updated.status_code == 200, updated.text
    # Live effect without restart: the same app's settings service sees it.
    value = await ops_env.app.state.settings_service.get("REQUEST_TTL_SECONDS")
    assert int(value) == current + 60
    # The DB-function write path audits the change (0008 admin_write_setting).
    assert (
        await _scalar(
            ops_env.sessions,
            select(AuditLog.id).where(AuditLog.entity_type == "setting"),
        )
        is not None
    )


async def test_payments_tranches_reconciliation_resolve_and_job_ledger(ops_env: OpsEnv) -> None:
    booking = await _booked_job(ops_env)
    _s, support = await ops_env.admin("support")
    _sa, super_admin = await ops_env.admin("super_admin")

    tranches = await ops_env.client.get(
        f"/api/v1/admin/payments/tranches?assignment_id={booking['assignment']}", headers=support
    )
    assert tranches.status_code == 200, tranches.text
    assert any(t["id"] == str(booking["tranches"][0]) for t in tranches.json()["items"])

    async with UnitOfWork(ops_env.sessions) as uow:
        run = ReconciliationRun(
            run_date=NOW.date(), provider="mock", status="completed", matched=1, mismatched=1
        )
        uow.session.raw.add(run)
        await uow.session.flush()
        item = ReconciliationItem(
            run_id=run.id,
            tranche_id=booking["tranches"][0],
            item_type="amount_mismatch",
            details={"expected": 1},
        )
        uow.session.raw.add(item)
        await uow.session.flush()
        item_id = item.id
        capture = await uow.session.scalar(
            select(PaymentCapture).where(PaymentCapture.tranche_id == booking["tranches"][0])
        )
        group = LedgerGroup(
            tranche_id=booking["tranches"][0],
            assignment_id=booking["assignment"],
            capture_id=capture.id,
            operation_event_key=f"prompt18-ledger:{capture.id}",
            phase="P1",
            reason="capture_applied",
            status="draft",
            occurred_at=NOW,
        )
        uow.session.raw.add(group)
        await uow.session.flush()
        uow.session.raw.add_all(
            [
                LedgerEntry(
                    entry_group_id=group.id,
                    tranche_id=booking["tranches"][0],
                    account="EMPLOYER_PAID_IN",
                    direction="debit",
                    amount_paise=60_000,
                    reason="capture_applied",
                    line_no=0,
                ),
                LedgerEntry(
                    entry_group_id=group.id,
                    tranche_id=booking["tranches"][0],
                    account="ESCROW_HELD",
                    direction="credit",
                    amount_paise=60_000,
                    reason="capture_applied",
                    line_no=1,
                ),
            ]
        )
        await uow.session.flush()
        group.status = "posted"  # entries first (draft-only trigger), then post
        group.posted_at = NOW

    resolved = await ops_env.client.post(
        f"/api/v1/admin/payments/reconciliation/items/{item_id}/resolve",
        headers=idem(super_admin),
        json={"reason": "amount_confirmed_with_provider"},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["resolved_by"] == str(_sa)
    again = await ops_env.client.post(
        f"/api/v1/admin/payments/reconciliation/items/{item_id}/resolve",
        headers=idem(super_admin),
        json={"reason": "amount_confirmed_with_provider"},
    )
    assert again.status_code == 409

    ledger = await ops_env.client.get(
        f"/api/v1/admin/jobs/{booking['job']}/ledger", headers=support
    )
    assert ledger.status_code == 200, ledger.text
    entries = ledger.json()["entries"]
    assert len(entries) == 2
    assert any(e["account"] == "ESCROW_HELD" and e["amount_paise"] == 60_000 for e in entries)


# ---------------------------------------------------------------------------
# Honour appeal overdue timer (Prompt 18 owner in M8)
# ---------------------------------------------------------------------------


async def _seed_appealable_event(ops_env: OpsEnv) -> tuple[uuid.UUID, uuid.UUID]:
    user_id, _h = await ops_env.user()
    admin_id = uuid.uuid4()
    async with UnitOfWork(ops_env.sessions) as uow:
        uow.session.raw.add(
            AdminUser(
                id=admin_id,
                email=f"{admin_id}@example.test",
                full_name="Appeal Fixture Admin",
                role="moderator",
                password_hash="x" * 60,
                totp_enabled=True,
                review_identity_attested=True,
                status="active",
            )
        )
        uow.session.raw.add(
            WorkerProfile(user_id=user_id, honour_score=50, honour_label=label_for(50))
        )
        await uow.session.flush()
        applied = await honour_service.admin_adjust(
            uow.session,
            admin=honour_service.AdminActor(actor_id=admin_id, session_id=uuid.uuid4()),
            user_id=user_id,
            role="worker",
            delta=-4,
            reason="documented penalty under review",
            operation_ref=f"p18appeal{uuid.uuid4().hex[:8]}",
            now=NOW,
            settings=StubSettings(),
        )
    return user_id, applied.id


async def test_honour_appeal_overdue_timer_alerts_and_decision_cancels(ops_env: OpsEnv) -> None:
    from app.db.models.trust_ops import HonourAppeal, ScheduledAction

    user_id, event_id = await _seed_appealable_event(ops_env)
    async with UnitOfWork(ops_env.sessions) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session,
            user_id=user_id,
            event_id=event_id,
            statement="The finding is not accurate",
            now=NOW,
        )
    appeal_id = uuid.UUID(submitted["id"])
    action = await _scalar(
        ops_env.sessions,
        select(ScheduledAction).where(
            ScheduledAction.action_type == "HONOUR_APPEAL_OVERDUE",
            ScheduledAction.entity_id == appeal_id,
        ),
    )
    assert action is not None
    assert action.run_at == NOW + dt.timedelta(hours=72)

    # Past the SLA with the appeal still open: support alert, no decision.
    ops_env.clock.set(NOW + dt.timedelta(hours=73))
    await _run_handler(
        ops_env.sessions,
        ops_env.clock,
        action_type="HONOUR_APPEAL_OVERDUE",
        entity_id=appeal_id,
        handler=honour_appeal_overdue,
    )
    assert (
        await _scalar(
            ops_env.sessions,
            select(AuditLog.id).where(AuditLog.action == "scheduler.honour_appeal_overdue"),
        )
        is not None
    )
    appeal_state = await _scalar(
        ops_env.sessions, select(HonourAppeal.state).where(HonourAppeal.id == appeal_id)
    )
    assert appeal_state == "open"  # the timer never decides (M8)

    # A second appeal decided in time has its timer cancelled atomically.
    user2, event2 = await _seed_appealable_event(ops_env)
    ops_env.clock.set(NOW)
    decider_id = uuid.uuid4()
    async with UnitOfWork(ops_env.sessions) as uow:
        uow.session.raw.add(
            AdminUser(
                id=decider_id,
                email=f"{decider_id}@example.test",
                full_name="Appeal Decider",
                role="moderator",
                password_hash="x" * 60,
                totp_enabled=True,
                review_identity_attested=True,
                status="active",
            )
        )
        await uow.session.flush()
        submitted2 = await honour_service.submit_appeal(
            uow.session, user_id=user2, event_id=event2, statement="wrong", now=NOW
        )
        appeal2 = uuid.UUID(submitted2["id"])
        decided = await honour_service.decide_appeal(
            uow.session,
            admin=honour_service.AdminActor(actor_id=decider_id, session_id=uuid.uuid4()),
            appeal_id=appeal2,
            decision="reject",
            reason="evidence reviewed",
            now=NOW,
            settings=_settings(),
        )
    assert decided["state"] == "rejected"
    action2 = await _scalar(
        ops_env.sessions,
        select(ScheduledAction.status).where(
            ScheduledAction.action_type == "HONOUR_APPEAL_OVERDUE",
            ScheduledAction.entity_id == appeal2,
        ),
    )
    assert action2 == "cancelled"


# ---------------------------------------------------------------------------
# Corrective gate §6: suspension notification materializes through the real
# OutboxPublisher and reaches a suspended recipient on opted-in channels.
# ---------------------------------------------------------------------------


class _CapturingSmsAdapter:
    provider_name = "fake-sms"
    test_only = True
    timeout_seconds = 2

    def __init__(self) -> None:
        self.submissions: list[dict[str, str]] = []

    async def estimate_cost_paise(self, *, channel: str, body: str) -> int:
        return 25

    async def submit(
        self, *, channel: str, recipient: str, title: str, body: str, operation_key: str
    ) -> Any:
        from app.modules.notifications.providers.base import SubmissionResult

        self.submissions.append(
            {
                "channel": channel,
                "recipient": recipient,
                "title": title,
                "body": body,
                "operation_key": operation_key,
            }
        )
        return SubmissionResult(
            accepted=True, provider_name=self.provider_name, provider_message_id="msg-test"
        )


async def _suspend_via_service(ops_env: OpsEnv, user_id: uuid.UUID) -> None:
    from app.modules.admin_console import operations as admin_operations

    admin_id, _headers = await ops_env.admin("moderator")
    async with UnitOfWork(ops_env.sessions) as uow:
        await admin_operations.suspend_user(
            uow.session,
            actor=admin_id,
            user_id=user_id,
            reason="gate_six_probe",
            now=ops_env.clock.now(),
        )


async def _run_publisher(ops_env: OpsEnv) -> dict[str, int]:
    from app.core.redis import create_redis
    from app.workers.outbox_publisher import OutboxPublisher

    redis_client = create_redis(ops_env.settings)
    try:
        publisher = OutboxPublisher(ops_env.sessions, ops_env.settings, ops_env.clock, redis_client)
        return await publisher.run_once()
    finally:
        await redis_client.aclose()


async def test_suspension_notification_materializes_via_real_publisher(
    ops_env: OpsEnv,
) -> None:
    from app.db.models.trust_ops import Notification, NotificationDelivery

    user_id, _headers = await ops_env.user()
    await _suspend_via_service(ops_env, user_id)

    result = await _run_publisher(ops_env)
    assert result["processed"] == 1 and result["failed"] == 0

    events = await _all(
        ops_env.sessions, select(OutboxEvent).where(OutboxEvent.aggregate_id == user_id)
    )
    assert [(e.event_type, e.status) for e in events] == [("account.suspended", "processed")]

    notes = await _all(
        ops_env.sessions, select(Notification).where(Notification.user_id == user_id)
    )
    assert [n.notification_type for n in notes] == ["account_suspended"]
    deliveries = await _all(
        ops_env.sessions,
        select(NotificationDelivery).where(NotificationDelivery.notification_id == notes[0].id),
    )
    assert [(d.channel, d.status) for d in deliveries] == [("in_app", "delivered")]
    audit_id = await _scalar(
        ops_env.sessions,
        select(AuditLog.id).where(AuditLog.action == "admin.user_suspended"),
    )
    assert audit_id is not None


async def test_suspension_sms_delivery_reaches_suspended_recipient(
    ops_env: OpsEnv,
) -> None:
    from app.core.redis import create_redis
    from app.db.models.trust_ops import (
        Notification,
        NotificationDelivery,
        NotificationPreference,
    )
    from app.modules.notifications.delivery import DeliveryWorker

    from tests.integration.test_notifications import QuotaSettings

    user_id, _headers = await ops_env.user()
    async with UnitOfWork(ops_env.sessions) as uow:
        uow.session.raw.add(
            NotificationPreference(
                user_id=user_id, channel="sms", event_class="account_suspended", enabled=True
            )
        )
    await _suspend_via_service(ops_env, user_id)
    publisher_result = await _run_publisher(ops_env)
    assert publisher_result["processed"] == 1

    notes = await _all(
        ops_env.sessions, select(Notification).where(Notification.user_id == user_id)
    )
    assert [n.notification_type for n in notes] == ["account_suspended"]

    adapter = _CapturingSmsAdapter()
    redis_client = create_redis(ops_env.settings)
    try:
        worker = DeliveryWorker(
            ops_env.sessions,
            ops_env.settings,
            ops_env.clock,
            redis_client,
            QuotaSettings(),
            adapters={"sms": adapter},
        )
        result = await worker.run_once()
    finally:
        await redis_client.aclose()
    assert result["submitted"] == 1 and result["blocked"] == 0, result
    assert len(adapter.submissions) == 1
    phone = await _scalar(ops_env.sessions, select(User.phone_e164).where(User.id == user_id))
    assert adapter.submissions[0]["recipient"] == phone
    deliveries = await _all(
        ops_env.sessions,
        select(NotificationDelivery).where(NotificationDelivery.notification_id == notes[0].id),
    )
    by_channel = {d.channel: (d.status, d.outcome) for d in deliveries}
    assert by_channel["sms"] == ("sent", "accepted")
    assert by_channel["in_app"] == ("delivered", "confirmed")


# ---------------------------------------------------------------------------
# Corrective gate §7/E-11: closure blocker inventory — every outstanding
# obligation category refuses admin soft-delete with an enumerated reason.
# ---------------------------------------------------------------------------


async def _delete_user(ops_env: OpsEnv, user_id: uuid.UUID) -> Any:
    _sa, super_admin = await ops_env.admin("super_admin")
    return await ops_env.client.post(
        f"/api/v1/admin/users/{user_id}/delete",
        headers=idem(super_admin),
        json={"reason": "closure_gate"},
    )


async def _update_tranche(ops_env: OpsEnv, tranche_id: uuid.UUID, **fields: Any) -> None:
    async with UnitOfWork(ops_env.sessions) as uow:
        tranche = await uow.session.raw.get_one(EscrowTranche, tranche_id)
        for key, value in fields.items():
            setattr(tranche, key, value)


async def test_user_delete_blocked_partially_released_residual(ops_env: OpsEnv) -> None:
    """PARTIALLY_RELEASED with undisposed principal blocks (the §7 gap the
    old status list missed)."""
    booking = await daily_booking(ops_env.sessions, ops_env.clock, wage=60_000, capture=60_000)
    await _update_tranche(
        ops_env,
        booking["tranches"][0],
        status="PARTIALLY_RELEASED",
        released_to_worker_paise=10_000,
        refunded_to_employer_paise=0,
    )
    resp = await _delete_user(ops_env, booking["worker"])
    assert resp.status_code == 409, resp.text
    categories = {b["category"] for b in resp.json()["error"]["details"]["blockers"]}
    assert "escrow_principal_held" in categories


async def test_user_delete_blocked_partially_captured_pending_funding(
    ops_env: OpsEnv,
) -> None:
    """A PENDING_FUNDING tranche holding a partial capture blocks: captured
    principal exists even though the tranche never reached FUNDED."""
    booking = await daily_booking(ops_env.sessions, ops_env.clock, wage=60_000, capture=30_000)
    await _update_tranche(
        ops_env,
        booking["tranches"][0],
        status="PENDING_FUNDING",
        released_to_worker_paise=0,
        refunded_to_employer_paise=0,
    )
    resp = await _delete_user(ops_env, booking["employer"])
    assert resp.status_code == 409, resp.text
    categories = {b["category"] for b in resp.json()["error"]["details"]["blockers"]}
    assert "escrow_principal_held" in categories


async def test_user_delete_blocked_open_dispute(ops_env: OpsEnv) -> None:
    booking = await daily_booking(ops_env.sessions, ops_env.clock)
    await _raise(
        ops_env.sessions,
        ops_env.clock,
        actor=booking["worker"],
        unit_type="work_day",
        unit_id=booking["days"][0],
    )
    resp = await _delete_user(ops_env, booking["worker"])
    assert resp.status_code == 409, resp.text
    categories = {b["category"] for b in resp.json()["error"]["details"]["blockers"]}
    assert "dispute_open" in categories


async def test_user_delete_blocked_live_assignment_then_succeeds(
    ops_env: OpsEnv,
) -> None:
    """A money-free live booking still blocks (the engagement itself is
    outstanding); once handled, closure proceeds."""
    booking = await daily_booking(ops_env.sessions, ops_env.clock, mode="RECORD_ONLY")
    assert booking["tranches"] == []
    resp = await _delete_user(ops_env, booking["employer"])
    assert resp.status_code == 409, resp.text
    blockers = resp.json()["error"]["details"]["blockers"]
    assert blockers == [{"category": "assignment_live", "count": 1}]

    async with UnitOfWork(ops_env.sessions) as uow:
        from app.db.models.jobs import BookingAssignment

        assignment = await uow.session.raw.get_one(BookingAssignment, booking["assignment"])
        assignment.status = "cancelled"

    closed = await _delete_user(ops_env, booking["employer"])
    assert closed.status_code == 200, closed.text
    row = await _first(
        ops_env.sessions,
        select(User.status, User.deleted_at).where(User.id == booking["employer"]),
    )
    assert row[0] == "deleted" and row[1] is not None


# ---------------------------------------------------------------------------
# Corrective gate §9 (mechanism): urgent safety categories route to support
# immediately; non-urgent categories do not. Catalogue/quota *values* are
# not specified in any contract doc (PROMPT_18/PART_M M6) — recorded as
# blocked-on-policy in the gate matrix rather than invented here.
# ---------------------------------------------------------------------------


async def _urgent_alerts_for(ops_env: OpsEnv, report_id: uuid.UUID) -> list[Any]:
    rows = await _all(
        ops_env.sessions,
        select(AuditLog).where(AuditLog.action == "user_report.urgent"),
    )
    return [r for r in rows if (r.after or {}).get("report_id") == str(report_id)]


async def test_safety_urgent_categories_route_immediately(ops_env: OpsEnv) -> None:
    reporter_id, reporter = await ops_env.user()

    urgent_subject_id, _urgent_headers = await ops_env.user()
    urgent = await ops_env.client.post(
        "/api/v1/reports",
        headers=reporter,
        json={"subject_user_id": str(urgent_subject_id), "category": "safety_urgent"},
    )
    assert urgent.status_code == 201, urgent.text
    alerts = await _urgent_alerts_for(ops_env, uuid.UUID(urgent.json()["id"]))
    assert len(alerts) == 1
    assert alerts[0].entity_id == urgent_subject_id

    loud_subject_id, _loud_headers = await ops_env.user()
    loud = await ops_env.client.post(
        "/api/v1/reports",
        headers=reporter,
        json={"subject_user_id": str(loud_subject_id), "category": "UNSAFE_WORKPLACE"},
    )
    assert loud.status_code == 201, loud.text
    assert len(await _urgent_alerts_for(ops_env, uuid.UUID(loud.json()["id"]))) == 1

    calm_subject_id, _calm_headers = await ops_env.user()
    calm = await ops_env.client.post(
        "/api/v1/reports",
        headers=reporter,
        json={"subject_user_id": str(calm_subject_id), "category": "fraud"},
    )
    assert calm.status_code == 201, calm.text
    assert await _urgent_alerts_for(ops_env, uuid.UUID(calm.json()["id"])) == []
    calm_row = await _first(
        ops_env.sessions,
        select(UserReport.status).where(UserReport.id == uuid.UUID(calm.json()["id"])),
    )
    assert calm_row[0] == "open"

    self_report = await ops_env.client.post(
        "/api/v1/reports",
        headers=reporter,
        json={"subject_user_id": str(reporter_id), "category": "fraud"},
    )
    assert self_report.status_code == 409, self_report.text
    assert self_report.json()["error"]["details"]["reason"] == "cannot_report_self"


# ---------------------------------------------------------------------------
# Corrective gate §10/E-16 Option A: consolidated GET /admin/support-queue.
# ---------------------------------------------------------------------------


async def _seed_support_queue(ops_env: OpsEnv) -> dict[str, Any]:
    _reporter_id, reporter = await ops_env.user()
    urgent_subject_id, _h1 = await ops_env.user()
    urgent = await ops_env.client.post(
        "/api/v1/reports",
        headers=reporter,
        json={"subject_user_id": str(urgent_subject_id), "category": "unsafe_workplace"},
    )
    assert urgent.status_code == 201, urgent.text
    calm_subject_id, _h2 = await ops_env.user()
    calm = await ops_env.client.post(
        "/api/v1/reports",
        headers=reporter,
        json={"subject_user_id": str(calm_subject_id), "category": "fraud"},
    )
    assert calm.status_code == 201, calm.text

    booking = await daily_booking(ops_env.sessions, ops_env.clock)
    dispute = await _raise(
        ops_env.sessions,
        ops_env.clock,
        actor=booking["worker"],
        unit_type="work_day",
        unit_id=booking["days"][0],
    )

    flagged_id, _h3 = await ops_env.user()
    data_request_id = uuid.uuid4()
    async with UnitOfWork(ops_env.sessions) as uow:
        uow.session.raw.add(
            DataRequest(
                id=data_request_id,
                user_id=flagged_id,
                request_type="export",
                status="requested",
            )
        )
        uow.session.raw.add(
            RiskFlag(user_id=flagged_id, flag_type="rapid_cancellations", score=90, status="open")
        )
    _appellant_id, event_id = await _seed_appealable_event(ops_env)
    async with UnitOfWork(ops_env.sessions) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session,
            user_id=_appellant_id,
            event_id=event_id,
            statement="The finding is not accurate",
            now=NOW,
        )
    return {
        "urgent_report": urgent.json()["id"],
        "calm_report": calm.json()["id"],
        "dispute": dispute["id"],
        "data_request": str(data_request_id),
        "appeal": submitted["id"],
    }


async def test_support_queue_merges_kinds_urgent_first(ops_env: OpsEnv) -> None:
    seeded = await _seed_support_queue(ops_env)
    _m, moderator = await ops_env.admin("moderator")
    resp = await ops_env.client.get("/api/v1/admin/support-queue", headers=moderator)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["counts"] == {
        "safety_report": 2,
        "dispute": 1,
        "data_request": 1,
        "honour_appeal": 1,
        "risk_flag": 1,
    }
    assert payload["total"] == 6
    items = payload["items"]
    assert len(items) == 6
    # Urgent workplace report leads the queue regardless of insertion order.
    assert items[0]["kind"] == "safety_report" and items[0]["urgent"] is True
    assert items[0]["id"] == seeded["urgent_report"]
    by_kind = {i["kind"]: i for i in items if i["kind"] != "safety_report"}
    assert by_kind["dispute"]["id"] == seeded["dispute"]
    assert by_kind["data_request"]["id"] == seeded["data_request"]
    assert by_kind["honour_appeal"]["id"] == seeded["appeal"]
    assert by_kind["risk_flag"]["flag_type"] == "rapid_cancellations"
    calm = next(i for i in items if i["id"] == seeded["calm_report"])
    assert calm["kind"] == "safety_report" and calm["urgent"] is False


async def test_support_queue_kind_filter_and_role_visibility(ops_env: OpsEnv) -> None:
    await _seed_support_queue(ops_env)
    _m, moderator = await ops_env.admin("moderator")

    filtered = await ops_env.client.get(
        "/api/v1/admin/support-queue?kind=risk_flag", headers=moderator
    )
    assert filtered.status_code == 200, filtered.text
    payload = filtered.json()
    assert payload["counts"] == {"risk_flag": 1}
    assert [i["kind"] for i in payload["items"]] == ["risk_flag"]

    bogus = await ops_env.client.get("/api/v1/admin/support-queue?kind=bogus", headers=moderator)
    assert bogus.status_code == 422, bogus.text

    # Support lacks the honour REVIEW permission: appeals stay invisible.
    _s, support = await ops_env.admin("support")
    visible = await ops_env.client.get("/api/v1/admin/support-queue", headers=support)
    assert visible.status_code == 200, visible.text
    support_payload = visible.json()
    assert "honour_appeal" not in support_payload["counts"]
    assert all(i["kind"] != "honour_appeal" for i in support_payload["items"])
    assert support_payload["counts"]["safety_report"] == 2

    unauthenticated = await ops_env.client.get("/api/v1/admin/support-queue")
    assert unauthenticated.status_code == 401


# ---------------------------------------------------------------------------
# Corrective gate §11: dashboard cache is shared Redis with role-isolated
# keys; /admin/ai/usage stays a Prompt-19 boundary (recorded suggestions
# only, no generation surface).
# ---------------------------------------------------------------------------


async def test_dashboard_cache_shared_redis_role_isolated(ops_env: OpsEnv) -> None:
    await _flush_dashboard_cache(ops_env)
    redis_client = ops_env.app.state.redis
    _m, moderator = await ops_env.admin("moderator")

    first = await ops_env.client.get("/api/v1/admin/dashboard", headers=moderator)
    assert first.status_code == 200, first.text
    assert first.json()["ai_usage_30d"]["cost_paise"] == 0
    assert await redis_client.get("mokama:admin:dashboard:v1:moderator") is not None

    # Evidence lands in the DB after the snapshot: moderator keeps being
    # served the cached snapshot from shared Redis.
    async with UnitOfWork(ops_env.sessions) as uow:
        uow.session.raw.add(
            AISuggestion(
                feature="dispute_summary",
                input_ref="prompt18-cache-test",
                output={},
                model="test-model",
                cost_estimate_paise=500,
            )
        )
    second = await ops_env.client.get("/api/v1/admin/dashboard", headers=moderator)
    assert second.json()["ai_usage_30d"]["cost_paise"] == 0
    assert second.json()["generated_at"] == first.json()["generated_at"]

    # Support reads under its own isolated key and computes fresh.
    _s, support = await ops_env.admin("support")
    support_view = await ops_env.client.get("/api/v1/admin/dashboard", headers=support)
    assert support_view.json()["ai_usage_30d"]["cost_paise"] == 500
    assert await redis_client.get("mokama:admin:dashboard:v1:support") is not None

    # Evicting the moderator key (TTL expiry equivalent) forces recompute.
    await redis_client.delete("mokama:admin:dashboard:v1:moderator")
    third = await ops_env.client.get("/api/v1/admin/dashboard", headers=moderator)
    assert third.json()["ai_usage_30d"]["cost_paise"] == 500

    # Prompt 19 boundary: usage reports recorded suggestions only.
    usage = await ops_env.client.get("/api/v1/admin/ai/usage", headers=moderator)
    assert usage.status_code == 200, usage.text
    assert usage.json()["total_cost_paise"] == 500
    assert usage.json()["by_feature"] == [
        {"feature": "dispute_summary", "requests": 1, "cost_paise": 500}
    ]


# ---------------------------------------------------------------------------
# Corrective gate §12: reconciliation disposition lifecycle
# (unset -> acknowledged -> investigated -> resolved; legacy resolve is the
# same terminal step).
# ---------------------------------------------------------------------------


async def _recon_item(ops_env: OpsEnv) -> uuid.UUID:
    async with UnitOfWork(ops_env.sessions) as uow:
        run = ReconciliationRun(
            run_date=NOW.date(), provider="mock", status="completed", matched=0, mismatched=1
        )
        uow.session.raw.add(run)
        await uow.session.flush()
        item = ReconciliationItem(
            run_id=run.id, tranche_id=None, item_type="amount_mismatch", details={"expected": 1}
        )
        uow.session.raw.add(item)
        await uow.session.flush()
        result = item.id
    return result


async def test_reconciliation_disposition_lifecycle(ops_env: OpsEnv) -> None:
    item_id = await _recon_item(ops_env)
    _sa, super_admin = await ops_env.admin("super_admin")
    base = f"/api/v1/admin/payments/reconciliation/items/{item_id}"

    premature = await ops_env.client.post(
        f"{base}/disposition",
        headers=idem(super_admin),
        json={"disposition": "investigated", "reason": "skipping acknowledgement"},
    )
    assert premature.status_code == 409, premature.text
    details = premature.json()["error"]["details"]
    assert details["reason"] == "reconciliation_disposition_conflict"
    assert details["disposition"] is None and details["requested"] == "investigated"

    acknowledged = await ops_env.client.post(
        f"{base}/disposition",
        headers=idem(super_admin),
        json={"disposition": "acknowledged", "reason": "owned by payments desk"},
    )
    assert acknowledged.status_code == 200, acknowledged.text
    body = acknowledged.json()
    assert body["disposition"] == "acknowledged"
    assert body["disposition_by"] == str(_sa)
    assert body["resolved_at"] is None

    repeated = await ops_env.client.post(
        f"{base}/disposition",
        headers=idem(super_admin),
        json={"disposition": "acknowledged", "reason": "again"},
    )
    assert repeated.status_code == 409, repeated.text

    investigated = await ops_env.client.post(
        f"{base}/disposition",
        headers=idem(super_admin),
        json={"disposition": "investigated", "reason": "provider queried"},
    )
    assert investigated.status_code == 200, investigated.text
    assert investigated.json()["disposition"] == "investigated"

    # Legacy resolve is the same terminal step and stamps both lifecycles.
    resolved = await ops_env.client.post(
        f"{base}/resolve", headers=idem(super_admin), json={"reason": "provider confirmed"}
    )
    assert resolved.status_code == 200, resolved.text
    resolved_body = resolved.json()
    assert resolved_body["disposition"] == "resolved"
    assert resolved_body["resolved_by"] == str(_sa)
    assert resolved_body["resolved_at"] is not None

    late = await ops_env.client.post(
        f"{base}/disposition",
        headers=idem(super_admin),
        json={"disposition": "acknowledged", "reason": "too late"},
    )
    assert late.status_code == 409, late.text
    assert late.json()["error"]["details"]["reason"] == "reconciliation_item_already_resolved"

    actions = await _all(
        ops_env.sessions,
        select(AuditLog.action)
        .where(AuditLog.entity_id == item_id)
        .order_by(AuditLog.created_at.asc()),
    )
    assert actions == [
        "payment.reconciliation_disposition",
        "payment.reconciliation_disposition",
        "payment.reconciliation_resolved",
    ]


async def test_reconciliation_disposition_resolve_shortcut_and_permissions(
    ops_env: OpsEnv,
) -> None:
    item_id = await _recon_item(ops_env)
    _sa, super_admin = await ops_env.admin("super_admin")
    _m, moderator = await ops_env.admin("moderator")
    _s, support = await ops_env.admin("support")
    base = f"/api/v1/admin/payments/reconciliation/items/{item_id}"

    for headers in (moderator, support):
        denied = await ops_env.client.post(
            f"{base}/disposition",
            headers=idem(headers),
            json={"disposition": "acknowledged", "reason": "ownership"},
        )
        assert denied.status_code == 403, denied.text

    bogus = await ops_env.client.post(
        f"{base}/disposition",
        headers=idem(super_admin),
        json={"disposition": "ignored", "reason": "nope"},
    )
    assert bogus.status_code == 422, bogus.text

    missing = await ops_env.client.post(
        f"/api/v1/admin/payments/reconciliation/items/{uuid.uuid4()}/disposition",
        headers=idem(super_admin),
        json={"disposition": "acknowledged", "reason": "ghost"},
    )
    assert missing.status_code == 404, missing.text

    # acknowledged -> resolved directly (investigate is optional).
    ack = await ops_env.client.post(
        f"{base}/disposition",
        headers=idem(super_admin),
        json={"disposition": "acknowledged", "reason": "owned"},
    )
    assert ack.status_code == 200, ack.text
    done = await ops_env.client.post(
        f"{base}/disposition",
        headers=idem(super_admin),
        json={"disposition": "resolved", "reason": "duplicate of provider advice"},
    )
    assert done.status_code == 200, done.text
    assert done.json()["disposition"] == "resolved"
    assert done.json()["resolved_at"] is not None
    assert done.json()["resolved_by"] == str(_sa)


# ---------------------------------------------------------------------------
# Corrective gate §13: audit export gates (recent TOTP, mandatory reason,
# bounded all-or-nothing size). The interactive viewer stays AUDIT_READ.
# ---------------------------------------------------------------------------


async def test_audit_export_recent_totp_reason_and_limit_gates(ops_env: OpsEnv) -> None:
    _sa, super_admin = await ops_env.admin("super_admin")

    entity_id = uuid.uuid4()
    async with UnitOfWork(ops_env.sessions) as uow:
        for index in range(2):
            uow.session.raw.add(
                AuditLog(
                    actor_type="system",
                    actor_id=None,
                    action=f"probe13.{index}",
                    entity_type="probe13",
                    entity_id=entity_id,
                    reason="gate13",
                    created_at=NOW,
                )
            )

    filtered = f"/api/v1/admin/audit-log.csv?entity_type=probe13&entity_id={entity_id}"

    blank_reason = await ops_env.client.get(f"{filtered}&reason=%20%20", headers=super_admin)
    assert blank_reason.status_code == 422, blank_reason.text

    overflow = await ops_env.client.get(
        f"{filtered}&reason=quarterly_review&limit=1", headers=super_admin
    )
    assert overflow.status_code == 409, overflow.text
    overflow_details = overflow.json()["error"]["details"]
    assert overflow_details["reason"] == "audit_export_exceeds_limit"
    assert overflow_details["limit"] == 1

    within = await ops_env.client.get(
        f"{filtered}&reason=quarterly_review&limit=2", headers=super_admin
    )
    assert within.status_code == 200, within.text
    data_lines = [ln for ln in within.text.splitlines()[1:] if ln.strip()]
    assert len(data_lines) == 2

    # Stale TOTP: export refuses (403) while the interactive viewer still
    # serves the super_admin (AUDIT_READ without recency).
    async with UnitOfWork(ops_env.sessions) as uow:
        session_row = await uow.session.scalar(
            select(AdminSession).where(AdminSession.admin_id == _sa)
        )
        assert session_row is not None
        session_row.recent_totp_at = ops_env.clock.now() - dt.timedelta(minutes=10)
    stale_export = await ops_env.client.get(
        f"{filtered}&reason=quarterly_review", headers=super_admin
    )
    assert stale_export.status_code == 403, stale_export.text
    viewer = await ops_env.client.get(
        f"/api/v1/admin/audit-log?entity_type=probe13&entity_id={entity_id}",
        headers=super_admin,
    )
    assert viewer.status_code == 200, viewer.text
    assert len(viewer.json()["items"]) == 2


# ---------------------------------------------------------------------------
# Corrective gate §15: appeal timer honours HONOUR_APPEAL_SLA_SECONDS and
# historical timers reconcile idempotently (dry-run + cursor resumable).
# ---------------------------------------------------------------------------


async def _appeal_action(ops_env: OpsEnv, appeal_id: uuid.UUID) -> Any:
    from app.db.models.trust_ops import ScheduledAction

    return await _first(
        ops_env.sessions,
        select(ScheduledAction.run_at, ScheduledAction.status).where(
            ScheduledAction.action_type == "HONOUR_APPEAL_OVERDUE",
            ScheduledAction.entity_id == appeal_id,
        ),
    )


async def test_submit_appeal_honours_configured_sla(ops_env: OpsEnv) -> None:
    user_id, event_id = await _seed_appealable_event(ops_env)
    async with UnitOfWork(ops_env.sessions) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session,
            user_id=user_id,
            event_id=event_id,
            statement="timer check",
            now=NOW,
            settings=StubSettings(HONOUR_APPEAL_SLA_SECONDS=3600),
        )
    appeal_id = uuid.UUID(submitted["id"])
    action = await _appeal_action(ops_env, appeal_id)
    assert tuple(action) == (NOW + dt.timedelta(hours=1), "pending")


async def _historical_appeal(
    ops_env: OpsEnv, *, created_at: dt.datetime, state: str = "open"
) -> uuid.UUID:
    from app.db.models.trust_ops import HonourAppeal

    user_id, event_id = await _seed_appealable_event(ops_env)
    async with UnitOfWork(ops_env.sessions) as uow:
        appeal = HonourAppeal(
            honour_event_id=event_id,
            appellant_id=user_id,
            state=state,
            created_at=created_at,
            updated_at=created_at,
        )
        uow.session.raw.add(appeal)
        await uow.session.flush()
        result = appeal.id
    return result


async def test_appeal_timer_reconciliation_restores_missing_and_cleans_stale(
    ops_env: OpsEnv,
) -> None:
    from app.db.models.trust_ops import HonourAppeal, ScheduledAction
    from app.modules.honour.reconcile import reconcile_appeal_timers

    # Historical open appeal with no timer at all (pre-Prompt-18 shape).
    historical_id = await _historical_appeal(ops_env, created_at=NOW - dt.timedelta(days=10))

    # Correct service-submitted timer -> unchanged.
    ok_user, ok_event = await _seed_appealable_event(ops_env)
    async with UnitOfWork(ops_env.sessions) as uow:
        ok_submitted = await honour_service.submit_appeal(
            uow.session, user_id=ok_user, event_id=ok_event, statement="fine", now=NOW
        )
    _ok_appeal_id = uuid.UUID(ok_submitted["id"])

    # Decided appeal whose timer was never cancelled (historical shape).
    stale_user, stale_event = await _seed_appealable_event(ops_env)
    async with UnitOfWork(ops_env.sessions) as uow:
        stale_submitted = await honour_service.submit_appeal(
            uow.session, user_id=stale_user, event_id=stale_event, statement="stale", now=NOW
        )
    stale_appeal_id = uuid.UUID(stale_submitted["id"])
    async with UnitOfWork(ops_env.sessions) as uow:
        appeal_row = await uow.session.raw.get_one(HonourAppeal, stale_appeal_id)
        appeal_row.state = "approved"

    # Live timer with a wrong deadline -> review-required, untouched.
    wrong_user, wrong_event = await _seed_appealable_event(ops_env)
    async with UnitOfWork(ops_env.sessions) as uow:
        wrong_submitted = await honour_service.submit_appeal(
            uow.session, user_id=wrong_user, event_id=wrong_event, statement="wrong", now=NOW
        )
    wrong_appeal_id = uuid.UUID(wrong_submitted["id"])
    async with UnitOfWork(ops_env.sessions) as uow:
        action_row = await uow.session.scalar(
            select(ScheduledAction).where(ScheduledAction.entity_id == wrong_appeal_id)
        )
        assert action_row is not None
        action_row.run_at = action_row.run_at + dt.timedelta(days=1)

    # Open appeal whose only timer is terminal-cancelled -> review-required.
    dead_user, dead_event = await _seed_appealable_event(ops_env)
    async with UnitOfWork(ops_env.sessions) as uow:
        dead_submitted = await honour_service.submit_appeal(
            uow.session, user_id=dead_user, event_id=dead_event, statement="dead", now=NOW
        )
    dead_appeal_id = uuid.UUID(dead_submitted["id"])
    async with UnitOfWork(ops_env.sessions) as uow:
        dead_action = await uow.session.scalar(
            select(ScheduledAction).where(ScheduledAction.entity_id == dead_appeal_id)
        )
        assert dead_action is not None
        dead_action.status = "cancelled"
        dead_action.cancelled_at = NOW

    report = await reconcile_appeal_timers(ops_env.sessions, now=NOW)
    assert report.inspected == 5
    assert report.scheduled == 1 and report.past_due == 1
    assert report.unchanged == 1
    assert report.cancelled_stale == 1
    assert report.skipped == 0
    assert report.review_required == 2
    assert set(report.review_appeal_ids) == {wrong_appeal_id, dead_appeal_id}
    assert report.next_cursor is None

    restored = await _appeal_action(ops_env, historical_id)
    assert tuple(restored) == (NOW - dt.timedelta(days=7), "pending")
    stale_action = await _appeal_action(ops_env, stale_appeal_id)
    assert stale_action[1] == "cancelled"
    wrong_action = await _appeal_action(ops_env, wrong_appeal_id)
    assert tuple(wrong_action) == (NOW + dt.timedelta(days=4), "pending")

    # Idempotent re-run: restored timer now counts unchanged, decided appeal
    # is a clean skip, nothing resurrects.
    again = await reconcile_appeal_timers(ops_env.sessions, now=NOW)
    assert again.scheduled == 0 and again.cancelled_stale == 0
    assert again.unchanged == 2 and again.skipped == 1 and again.review_required == 2
    action_count = await _scalar(
        ops_env.sessions,
        select(ScheduledAction.id).where(ScheduledAction.entity_id == historical_id),
    )
    assert action_count is not None


async def test_appeal_timer_reconciliation_dry_run_and_cursor(ops_env: OpsEnv) -> None:
    from app.db.models.trust_ops import ScheduledAction
    from app.modules.honour.reconcile import reconcile_appeal_timers

    first_id = await _historical_appeal(ops_env, created_at=NOW - dt.timedelta(days=9))
    second_id = await _historical_appeal(ops_env, created_at=NOW - dt.timedelta(days=8))

    dry = await reconcile_appeal_timers(ops_env.sessions, now=NOW, dry_run=True)
    assert dry.dry_run is True and dry.scheduled == 2 and dry.past_due == 2
    for appeal_id in (first_id, second_id):
        assert await _appeal_action(ops_env, appeal_id) is None

    page_one = await reconcile_appeal_timers(ops_env.sessions, now=NOW, batch_size=1)
    assert page_one.scheduled == 1 and page_one.next_cursor is not None
    assert await _appeal_action(ops_env, first_id) is not None
    assert await _appeal_action(ops_env, second_id) is None

    page_two = await reconcile_appeal_timers(
        ops_env.sessions, now=NOW, batch_size=1, cursor=page_one.next_cursor
    )
    assert page_two.scheduled == 1 and page_two.next_cursor is None
    assert await _appeal_action(ops_env, second_id) is not None

    actions = await _all(
        ops_env.sessions,
        select(ScheduledAction.id).where(
            ScheduledAction.action_type == "HONOUR_APPEAL_OVERDUE",
            ScheduledAction.entity_id.in_([first_id, second_id]),
        ),
    )
    assert len(actions) == 2
