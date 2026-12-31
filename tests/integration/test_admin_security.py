"""Administrator security through real ASGI clients, PostgreSQL and Redis."""

from __future__ import annotations

import asyncio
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
from app.core.config import PaymentMode, Settings
from app.core.security import generate_token, hash_password
from app.core.uow import UnitOfWork
from app.db.models.identity import AdminSession, AdminUser, User
from app.db.models.trust_ops import AuditLog
from app.main import create_app
from app.modules.admin_auth.credentials import HashSlots
from app.modules.admin_auth.service import AdminAuth
from app.modules.auth.tokens import issue_access
from app.modules.reference.settings_service import SettingsService
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

PASSWORD = "stable river marsh canoe"
PREFIX = "/api/v1/admin/auth"


@dataclass
class Environment:
    settings: Settings
    clock: FrozenClock
    sessions: async_sessionmaker[AsyncSession]
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient]
    caches: tuple[SettingsService, SettingsService]

    @property
    def service(self) -> AdminAuth:
        return AdminAuth(self.sessions, self.settings, self.clock, HashSlots())

    async def admin(
        self, role: str = "super_admin", *, enrolled: bool = False
    ) -> tuple[uuid.UUID, str, str]:
        actor = uuid.uuid4()
        email = f"{actor}@example.test"
        secret = pyotp.random_base32()
        async with UnitOfWork(self.sessions) as uow:
            uow.session.raw.add(
                AdminUser(
                    id=actor,
                    email=email,
                    full_name="Test Admin",
                    role=role,
                    password_hash=hash_password(PASSWORD),
                    totp_enabled=enrolled,
                    totp_secret_encrypted=self.service.cipher.encrypt(secret, f"admin-totp:{actor}")
                    if enrolled
                    else None,
                    review_identity_attested=True,
                )
            )
        return actor, email, secret

    async def direct_session(self, actor: uuid.UUID, *, recent: bool = True) -> dict[str, str]:
        async with UnitOfWork(self.sessions) as uow:
            admin = await uow.session.raw.get(AdminUser, actor)
            assert admin is not None
            pair = await self.service._issue(uow.session, admin, self.clock.now())
            if recent:
                await uow.session.flush()
                record = await uow.session.raw.get(
                    AdminSession, self.service.parse(str(pair["access_token"])).session
                )
                assert record is not None
                record.recent_totp_at = self.clock.now()
        return headers(pair)


@pytest.fixture
async def admin_env(
    test_settings: Settings, sessionmaker: async_sessionmaker[AsyncSession], truncate_tables: None
) -> AsyncIterator[Environment]:
    settings = test_settings.model_copy(
        update={
            "admin_jwt_secrets": [generate_token()],
            "jwt_secrets": [generate_token()],
            "payment_mode": PaymentMode.RECORD_ONLY,
            "identity_encryption_keys": [
                urlsafe_b64encode(uuid.uuid4().bytes + uuid.uuid4().bytes).decode()
            ],
        }
    )
    clock = FrozenClock(SystemClock().now())
    x = create_app(settings, clock=clock)
    y = create_app(settings, clock=clock)
    ip = f"198.19.{uuid.uuid4().int % 255}.{uuid.uuid4().int % 255}"
    async with (
        x.router.lifespan_context(x),
        y.router.lifespan_context(y),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=x, client=(ip, 101)), base_url="http://test"
        ) as left,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=y, client=(ip, 102)), base_url="http://test"
        ) as right,
    ):
        yield Environment(
            settings,
            clock,
            sessionmaker,
            (left, right),
            (x.state.settings_service, y.state.settings_service),
        )


def headers(pair: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {pair['access_token']}"}


async def initiate(client: httpx.AsyncClient, email: str, password: str = PASSWORD) -> str:
    result = await client.post(f"{PREFIX}/login", json={"email": email, "password": password})
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    assert "access_token" not in result.json()
    return str(result.json()["challenge_id"])


async def enroll(
    env: Environment, challenge: str, password: str | None = None
) -> tuple[dict[str, Any], pyotp.TOTP]:
    client = env.clients[0]
    setup = await client.post(f"{PREFIX}/2fa/setup", json={"challenge_id": challenge})
    assert setup.status_code == 200, setup.text
    assert setup.headers["cache-control"] == "no-store"
    totp = pyotp.parse_uri(setup.json()["provisioning_uri"])
    assert isinstance(totp, pyotp.TOTP)
    body = {"challenge_id": challenge, "code": totp.at(env.clock.now())}
    if password is not None:
        body["new_password"] = password
    confirmation = await client.post(f"{PREFIX}/2fa/confirm", json=body)
    assert confirmation.status_code == 200, confirmation.text
    assert confirmation.headers["cache-control"] == "no-store"
    assert (await client.post(f"{PREFIX}/2fa/confirm", json=body)).status_code == 401
    return dict(confirmation.json()), totp


async def test_bootstrap_enrollment_and_totp_replay_across_clients(admin_env: Environment) -> None:
    env = admin_env
    left, right = env.clients
    admin_id, email, _ = await env.admin()
    challenge = await initiate(left, email)
    pair, otp = await enroll(env, challenge)
    assert len(pair["backup_codes"]) == 10
    assert (await left.get(f"{PREFIX}/sessions", headers=headers(pair))).status_code == 200
    one = await initiate(left, email)
    two = await initiate(right, email)
    env.clock.advance(seconds=30)
    code = otp.at(env.clock.now())
    outcomes = await asyncio.gather(
        left.post(f"{PREFIX}/2fa", json={"challenge_id": one, "code": code}),
        right.post(f"{PREFIX}/2fa", json={"challenge_id": two, "code": code}),
    )
    assert sorted(result.status_code for result in outcomes) == [200, 401]
    next_one = await initiate(left, email)
    next_two = await initiate(right, email)
    code = pair["backup_codes"][0]
    outcomes = await asyncio.gather(
        left.post(f"{PREFIX}/2fa", json={"challenge_id": next_one, "code": code, "backup": True}),
        right.post(f"{PREFIX}/2fa", json={"challenge_id": next_two, "code": code, "backup": True}),
    )
    assert sorted(result.status_code for result in outcomes) == [200, 401]
    async with env.sessions() as db:
        record = await db.get(AdminUser, admin_id)
        assert record is not None and record.last_totp_step == otp.timecode(env.clock.now())
        assert record.backup_codes_hash and len(record.backup_codes_hash) == 9
        assert otp.secret not in (record.totp_secret_encrypted or "")


async def test_failed_login_commits_lockout_and_is_generic(admin_env: Environment) -> None:
    env = admin_env
    actor, email, _ = await env.admin(enrolled=True)
    first, second = env.clients
    unknown = await first.post(
        f"{PREFIX}/login", json={"email": "unknown@example.test", "password": "incorrect"}
    )
    outcomes = await asyncio.gather(
        *(
            env.clients[index % 2].post(
                f"{PREFIX}/login", json={"email": email, "password": "incorrect"}
            )
            for index in range(5)
        )
    )
    assert all(item.status_code == unknown.status_code == 401 for item in outcomes)
    assert all(
        item.json()["error"]["message"] == unknown.json()["error"]["message"] for item in outcomes
    )
    async with env.sessions() as db:
        record = await db.get(AdminUser, actor)
        assert record is not None and record.failed_login_count == 5
        assert record.locked_until == env.clock.now() + dt.timedelta(minutes=15)
    assert (
        await second.post(f"{PREFIX}/login", json={"email": email, "password": PASSWORD})
    ).status_code == 401
    env.clock.advance(seconds=900)
    assert await initiate(second, email)
    for _ in range(7):
        outcome = await first.post(f"{PREFIX}/login", json={"email": email, "password": PASSWORD})
    assert outcome.status_code == 429


async def test_domains_refresh_replay_and_expiry(admin_env: Environment) -> None:
    env = admin_env
    first, second = env.clients
    actor, email, secret = await env.admin(enrolled=True)
    challenge = await initiate(first, email)
    login = await first.post(
        f"{PREFIX}/2fa",
        json={"challenge_id": challenge, "code": pyotp.TOTP(secret).at(env.clock.now())},
    )
    assert login.status_code == 200
    pair = login.json()
    assert (await first.get("/api/v1/me", headers=headers(pair))).status_code == 401
    user_access = issue_access(
        env.settings, user_id=actor, session_id=uuid.uuid4(), roles=[], now=env.clock.now()
    )
    assert (
        await first.get(f"{PREFIX}/sessions", headers=headers({"access_token": user_access}))
    ).status_code == 401
    token = pair["refresh_token"]
    outcomes = await asyncio.gather(
        first.post(f"{PREFIX}/refresh", json={"refresh_token": token}),
        second.post(f"{PREFIX}/refresh", json={"refresh_token": token}),
    )
    assert sorted(result.status_code for result in outcomes) == [200, 401]
    winner = next(result.json() for result in outcomes if result.status_code == 200)
    assert (await first.get(f"{PREFIX}/sessions", headers=headers(winner))).status_code == 401
    async with env.sessions() as db:
        rows = list(
            (await db.scalars(select(AdminSession).where(AdminSession.admin_id == actor))).all()
        )
        assert len(rows) == 2 and all(row.revoke_reason == "refresh_replay" for row in rows)
        assert len({row.expires_at for row in rows}) == 1
    env.clock.advance(seconds=30)
    challenge = await initiate(first, email)
    login = await first.post(
        f"{PREFIX}/2fa",
        json={"challenge_id": challenge, "code": pyotp.TOTP(secret).at(env.clock.now())},
    )
    env.clock.advance(seconds=1800)
    assert (
        await first.post(f"{PREFIX}/refresh", json={"refresh_token": login.json()["refresh_token"]})
    ).status_code == 401


async def test_one_use_provisioning_recent_boundary_and_disable(
    admin_env: Environment,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.db.models.idempotency import IdempotencyKey

    caplog.set_level("INFO", logger="httpx")
    env = admin_env
    client = env.clients[0]
    super_id, _, _ = await env.admin(enrolled=True)
    admin_headers = await env.direct_session(super_id)
    response = await client.post(
        "/api/v1/admin/admin-users",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "email": "operator@example.test",
            "full_name": "Support Operator",
            "reason_code": "pilot_staff",
        },
    )
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    member = response.json()
    credential = member["bootstrap_credential"]
    challenge = await initiate(client, member["email"], credential)
    assert (
        await client.post(
            f"{PREFIX}/login", json={"email": member["email"], "password": credential}
        )
    ).status_code == 401
    pair, totp = await enroll(env, challenge, PASSWORD)
    assert "HTTP Request" in caplog.text
    for secret in (
        credential,
        PASSWORD,
        totp.secret,
        pair["access_token"],
        pair["refresh_token"],
        *pair["backup_codes"],
    ):
        assert secret not in caplog.text
    assert (await client.get("/api/v1/admin/settings", headers=headers(pair))).status_code == 403
    env.clock.advance(seconds=300)
    path = f"/api/v1/admin/admin-users/{member['id']}/disable"
    assert (
        await client.post(path, headers=admin_headers, json={"reason_code": "test_disable"})
    ).status_code == 403
    renewed = await env.direct_session(super_id)
    assert (
        await client.post(path, headers=renewed, json={"reason_code": "test_disable"})
    ).status_code == 200
    assert (await client.get(f"{PREFIX}/sessions", headers=headers(pair))).status_code == 401
    async with env.sessions() as db:
        assert not (await db.scalars(select(AuditLog).where(AuditLog.reason == credential))).all()
        assert await db.get(User, uuid.UUID(member["id"])) is None
        assert not (await db.scalars(select(IdempotencyKey))).all()


async def test_maker_checker_binding_and_concurrent_execution(admin_env: Environment) -> None:
    from app.db.models.identity import AdminActionApproval
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    env = admin_env
    first, second = env.clients
    maker, _, _ = await env.admin(enrolled=True)
    checker, _, _ = await env.admin(enrolled=True)
    target, _, _ = await env.admin("support", enrolled=True)
    maker_headers, checker_headers, target_headers = await asyncio.gather(
        env.direct_session(maker), env.direct_session(checker), env.direct_session(target)
    )
    path = f"/api/v1/admin/admin-users/{target}/role-grants"
    body = {"role": "moderator", "reason_code": "review_team"}
    requested = await first.post(path, json=body, headers=maker_headers)
    assert requested.status_code == 201, requested.text
    approval = requested.json()["id"]
    assert (
        await first.post(f"{path}/{approval}/approve", json=body, headers=maker_headers)
    ).status_code == 403
    assert (
        await second.post(f"{path}/{approval}/approve", json=body, headers=target_headers)
    ).status_code == 403
    rejected = await first.post(path, json=body, headers=maker_headers)
    rejected_id = rejected.json()["id"]
    assert (
        await second.post(f"{path}/{rejected_id}/reject", json=body, headers=checker_headers)
    ).status_code == 200
    assert (
        await first.post(f"{path}/{rejected_id}/execute", json=body, headers=maker_headers)
    ).status_code == 409
    changed = {**body, "role": "super_admin"}
    assert (
        await second.post(f"{path}/{approval}/approve", json=changed, headers=checker_headers)
    ).status_code == 409
    accepted = await second.post(f"{path}/{approval}/approve", json=body, headers=checker_headers)
    assert accepted.status_code == 200, accepted.text
    async with env.sessions.begin() as db:
        await db.execute(
            text("""CREATE FUNCTION public.test_reject_role_audit() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'fixture audit failure'; END $$""")
        )
        await db.execute(
            text("""CREATE TRIGGER test_reject_role_audit BEFORE INSERT ON public.audit_log
            FOR EACH ROW WHEN (NEW.action = 'admin.role_grant.execute')
            EXECUTE FUNCTION public.test_reject_role_audit()""")
        )
    try:
        with pytest.raises(DBAPIError, match="fixture audit failure"):
            await first.post(f"{path}/{approval}/execute", json=body, headers=maker_headers)
        async with env.sessions() as db:
            record = await db.get(AdminActionApproval, uuid.UUID(approval))
            member = await db.get(AdminUser, target)
            assert record and record.state == "approved" and record.executed_at is None
            assert member and member.role == "support"
        assert (await first.get(f"{PREFIX}/sessions", headers=target_headers)).status_code == 200
    finally:
        async with env.sessions.begin() as db:
            await db.execute(text("DROP FUNCTION public.test_reject_role_audit() CASCADE"))
    results = await asyncio.gather(
        first.post(f"{path}/{approval}/execute", json=body, headers=maker_headers),
        second.post(f"{path}/{approval}/execute", json=body, headers=checker_headers),
    )
    assert sorted(result.status_code for result in results) == [200, 409]
    assert (await first.get(f"{PREFIX}/sessions", headers=target_headers)).status_code == 401
    async with env.sessions() as db:
        updated_admin = await db.get(AdminUser, target)
        assert updated_admin is not None and updated_admin.role == "moderator"


async def test_concurrent_super_admin_disablement_preserves_one(admin_env: Environment) -> None:
    env = admin_env
    a, _, _ = await env.admin(enrolled=True)
    b, _, _ = await env.admin(enrolled=True)
    auth_a, auth_b = await asyncio.gather(env.direct_session(a), env.direct_session(b))
    body = {"reason_code": "access_change"}
    outcomes = await asyncio.gather(
        env.clients[0].post(f"/api/v1/admin/admin-users/{b}/disable", json=body, headers=auth_a),
        env.clients[1].post(f"/api/v1/admin/admin-users/{a}/disable", json=body, headers=auth_b),
    )
    assert sorted(result.status_code for result in outcomes) == [200, 401]
    async with env.sessions() as db:
        assert (
            sum(item.status == "active" for item in (await db.scalars(select(AdminUser))).all())
            == 1
        )


async def test_recent_totp_reauth_and_password_rotation(admin_env: Environment) -> None:
    env = admin_env
    client = env.clients[0]
    actor, email, secret = await env.admin(enrolled=True)
    headers_ = await env.direct_session(actor, recent=False)
    path = f"{PREFIX}/password/change"
    body = {"new_password": "rather long independent passphrase"}
    assert (await client.post(path, json=body, headers=headers_)).status_code == 403
    proof = {"password": PASSWORD, "code": pyotp.TOTP(secret).at(env.clock.now())}
    assert (await client.post(f"{PREFIX}/reauth", json=proof, headers=headers_)).status_code == 204
    assert (await client.post(f"{PREFIX}/reauth", json=proof, headers=headers_)).status_code == 401
    assert (await client.post(path, json=body, headers=headers_)).status_code == 204
    assert (await client.get(f"{PREFIX}/sessions", headers=headers_)).status_code == 401
    assert (
        await client.post(f"{PREFIX}/login", json={"email": email, "password": PASSWORD})
    ).status_code == 401
    assert await initiate(client, email, body["new_password"])


async def test_settings_api_typed_write_cache_and_idempotency(admin_env: Environment) -> None:
    from app.db.models.reference import Setting

    env = admin_env
    client = env.clients[0]
    actor, _, _ = await env.admin(enrolled=True)
    root = await env.direct_session(actor)
    async with UnitOfWork(env.sessions) as uow:
        uow.session.raw.add(Setting(key="REQUEST_TTL_SECONDS", value=600))
    path = "/api/v1/admin/settings"
    assert await env.caches[0].get("REQUEST_TTL_SECONDS") == 600
    assert await env.caches[1].get("REQUEST_TTL_SECONDS") == 600
    listing = await client.get(path, headers=root)
    assert listing.status_code == 200 and listing.json()["items"][0]["value"] == 600
    for key, value in [
        ("REQUEST_TTL_SECONDS", "601"),
        ("REQUEST_TTL_SECONDS", 0),
        ("PAYMENT_MODE", "ESCROW"),
    ]:
        result = await client.put(
            f"{path}/{key}",
            json={"reason_code": "settings_test", "value": value},
            headers={**root, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert result.status_code == 422, result.text
    hdr = {**root, "Idempotency-Key": str(uuid.uuid4())}
    body = {"reason_code": "settings_test", "value": 601}
    outcome = await client.put(f"{path}/REQUEST_TTL_SECONDS", json=body, headers=hdr)
    assert outcome.status_code == 200, outcome.text
    assert await env.caches[0].get("REQUEST_TTL_SECONDS") == 601
    for _ in range(100):
        if await env.caches[1].get("REQUEST_TTL_SECONDS") == 601:
            break
        await asyncio.sleep(0.02)
    assert await env.caches[1].get("REQUEST_TTL_SECONDS") == 601
    assert (
        await client.put(f"{path}/REQUEST_TTL_SECONDS", json=body, headers=hdr)
    ).json() == outcome.json()
    assert (
        await client.put(f"{path}/REQUEST_TTL_SECONDS", json={**body, "value": 602}, headers=hdr)
    ).status_code == 409
    async with env.sessions() as db:
        records = list(
            (
                await db.scalars(select(AuditLog).where(AuditLog.action == "admin.settings_update"))
            ).all()
        )
        assert (
            len(records) == 1
            and records[0].actor_id == actor
            and records[0].before == {"key": "REQUEST_TTL_SECONDS", "value": 600}
        )


async def test_review_rbac_decision_and_idempotency(admin_env: Environment) -> None:
    from app.db.models.identity import ApprovalRequest, UserRoleAssignment

    env = admin_env
    moderator, _, _ = await env.admin("moderator", enrolled=True)
    support, _, _ = await env.admin("support", enrolled=True)
    mod_auth, help_auth = await asyncio.gather(
        env.direct_session(moderator), env.direct_session(support)
    )
    user_id, request_id = uuid.uuid4(), uuid.uuid4()
    from app.db.models.identity import WorkerProfile

    async with UnitOfWork(env.sessions) as uow:
        uow.session.raw.add(
            User(
                id=user_id,
                phone_e164="+916000000101",
                status="active",
                phone_verified_at=env.clock.now(),
                adult_eligibility_status="self_declared",
            )
        )
        await uow.session.flush()
        uow.session.raw.add_all(
            [
                UserRoleAssignment(user_id=user_id, role="worker", role_status="under_review"),
                UserRoleAssignment(user_id=user_id, role="employer", role_status="active"),
                WorkerProfile(user_id=user_id),
                ApprovalRequest(
                    id=request_id,
                    user_id=user_id,
                    role="worker",
                    state="submitted",
                    proposed_fields={"profile_id": str(uuid.uuid4())},
                    due_at=env.clock.now() - dt.timedelta(seconds=1),
                ),
            ]
        )
    first, second = env.clients
    for queue in (
        "approvals",
        "verification-documents",
        "profile-change-requests",
        "phone-recoveries",
        "settings",
        "admin-users",
    ):
        assert (await first.get(f"/api/v1/admin/{queue}", headers=help_auth)).status_code == 403
    assert (await first.get("/api/v1/admin/phone-recoveries", headers=mod_auth)).status_code == 403
    path = "/api/v1/admin/approvals"
    result = await first.get(path, headers=mod_auth)
    assert result.status_code == 200 and result.json()["items"][0]["overdue"] is True
    assert (await first.get(f"{path}/{request_id}", headers=mod_auth)).status_code == 200
    hdr = {**mod_auth, "Idempotency-Key": str(uuid.uuid4())}
    body = {"reason_code": "incomplete_profile"}
    assert (
        await first.post(f"{path}/{request_id}/approve", json=body, headers=hdr)
    ).status_code == 409
    results = await asyncio.gather(
        first.post(f"{path}/{request_id}/reject", json=body, headers=hdr),
        second.post(
            f"{path}/{request_id}/reject",
            json=body,
            headers={**hdr, "Idempotency-Key": str(uuid.uuid4())},
        ),
    )
    assert sorted(item.status_code for item in results) == [200, 409]
    async with env.sessions() as db:
        user = await db.get(User, user_id)
        assert user is not None and user.status == "active"
        roles = (
            await db.scalars(
                select(UserRoleAssignment).where(UserRoleAssignment.user_id == user_id)
            )
        ).all()
        assert {row.role: row.role_status for row in roles} == {
            "worker": "rejected",
            "employer": "active",
        }


def clean_file(
    user: uuid.UUID, purpose: str, now: dt.datetime, *, recovery: uuid.UUID | None = None
) -> Any:
    from app.db.models.identity import File

    fid = uuid.uuid4()
    storage_key = f"final/{fid.hex}{fid.hex}"
    return File(
        id=fid,
        owner_user_id=user,
        purpose=purpose,
        recovery_request_id=recovery,
        storage_key=storage_key,
        sanitized_storage_key=storage_key,
        content_type="application/pdf",
        size_bytes=25,
        sha256="a" * 64,
        scan_sha256="a" * 64,
        scan_engine="synthetic",
        scan_completed_at=now,
        scanned_status="clean",
    )


async def test_document_and_profile_change_decisions(
    admin_env: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.db.models.identity import (
        ApprovalRequest,
        Consent,
        EmployerProfile,
        ProfileChangeRequest,
        UserRoleAssignment,
        VerificationDocument,
    )
    from app.db.models.reference import Block, District, State
    from app.modules.users.service import notice_catalogue, profile_change_baseline
    from app.modules.users.storage import LocalStorage

    env = admin_env
    assert env.settings.payment_mode is PaymentMode.RECORD_ONLY
    client = env.clients[0]
    actor, _, _ = await env.admin("moderator", enrolled=True)
    auth = await env.direct_session(actor)
    uid, state, district, block = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    doc_id, change_id, stale_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = env.clock.now()
    async with UnitOfWork(env.sessions) as uow:
        uow.session.raw.add_all(
            [
                User(
                    id=uid,
                    phone_e164="+916000000104",
                    status="active",
                    phone_verified_at=now,
                    adult_eligibility_status="self_declared",
                ),
                State(id=state, code="ZZ", name_en="Synthetic"),
            ]
        )
        await uow.session.flush()
        uow.session.raw.add(District(id=district, state_id=state, name_en="Synthetic"))
        await uow.session.flush()
        uow.session.raw.add(Block(id=block, district_id=district, name_en="Synthetic"))
        await uow.session.flush()
        file = clean_file(uid, "gst_doc", now)
        profile = EmployerProfile(
            user_id=uid,
            employer_type="individual",
            display_name="Old Name",
            state_id=state,
            district_id=district,
            block_id=block,
        )
        uow.session.raw.add_all(
            [
                file,
                profile,
                UserRoleAssignment(user_id=uid, role="employer", role_status="under_review"),
            ]
        )
        for notice in notice_catalogue("test")[:1]:
            uow.session.raw.add(
                Consent(
                    user_id=uid,
                    role="employer",
                    consent_type=notice["consent_type"],
                    version=notice["version"],
                    language="en",
                    content_sha256=notice["content_sha256"],
                    granted=True,
                    granted_at=now,
                )
            )
        await uow.session.flush()
        approval_id = uuid.uuid4()
        uow.session.raw.add(
            ApprovalRequest(
                id=approval_id,
                user_id=uid,
                role="employer",
                state="submitted",
                proposed_fields={"profile_id": str(profile.id)},
            )
        )
        uow.session.raw.add_all(
            [
                VerificationDocument(
                    id=doc_id, user_id=uid, role="employer", doc_type="gst", file_id=file.id
                ),
                ProfileChangeRequest(
                    id=change_id,
                    user_id=uid,
                    role="employer",
                    state="submitted",
                    proposed_fields={"display_name": "New Name"},
                    baseline_hash=profile_change_baseline(profile, {"display_name": "New Name"}),
                ),
                ProfileChangeRequest(
                    id=stale_id,
                    user_id=uid,
                    role="employer",
                    state="rejected",
                    proposed_fields={"display_name": "Stale Name"},
                    baseline_hash="0" * 64,
                ),
            ]
        )
    root = "/api/v1/admin"
    doc = f"{root}/verification-documents/{doc_id}"
    assert (await client.get(f"{doc}/evidence/{uuid.uuid4()}/url", headers=auth)).status_code == 404
    download_url = LocalStorage.download_url

    async def audited_download(
        storage: LocalStorage,
        file_id: uuid.UUID,
        key: str,
        expires: int,
        version: str | None = None,
    ) -> str:
        async with env.sessions() as db:
            event = (
                await db.scalars(
                    select(AuditLog).where(
                        AuditLog.action == "admin.review_evidence_access",
                        AuditLog.entity_id == doc_id,
                    )
                )
            ).one()
            assert event.actor_id == actor
        return await download_url(storage, file_id, key, expires, version)

    monkeypatch.setattr(LocalStorage, "download_url", audited_download)
    result = await client.get(f"{doc}/evidence/{doc_id}/url", headers=auth)
    assert result.status_code == 200, result.text
    assert result.json()["expires_at"] == int(now.timestamp()) + 60
    assert "final/" not in result.json()["download_url"]
    hdr = {**auth, "Idempotency-Key": str(uuid.uuid4())}
    result = await client.post(
        f"{doc}/approve", headers=hdr, json={"reason_code": "synthetic_review"}
    )
    assert result.status_code == 200 and result.json()["state"] == "accepted"
    approve_role = f"{root}/approvals/{approval_id}/approve"
    role_response = await client.post(
        approve_role, headers=hdr, json={"reason_code": "verified_profile"}
    )
    assert role_response.status_code == 403
    notice = notice_catalogue("test")[1]
    async with UnitOfWork(env.sessions) as uow:
        uow.session.raw.add(
            Consent(
                user_id=uid,
                role="employer",
                consent_type=notice["consent_type"],
                version=notice["version"],
                language="en",
                content_sha256=notice["content_sha256"],
                granted=True,
                granted_at=now,
            )
        )
    async with UnitOfWork(env.sessions) as uow:
        subject = await uow.session.raw.get(User, uid)
        assert subject is not None
        subject.adult_eligibility_status = "unknown"
    denied = await client.post(approve_role, headers=hdr, json={"reason_code": "verified_profile"})
    assert (
        denied.status_code == 422
        and denied.json()["error"]["details"]["reason"] == "AGE_NOT_ESTABLISHED"
    )
    async with UnitOfWork(env.sessions) as uow:
        subject = await uow.session.raw.get(User, uid)
        assert subject is not None
        subject.adult_eligibility_status = "self_declared"
    role_response = await client.post(
        approve_role, headers=hdr, json={"reason_code": "verified_profile"}
    )
    assert role_response.status_code == 200, role_response.text
    change = f"{root}/profile-change-requests/{change_id}/approve"
    result = await client.post(
        change, headers=hdr, json={"reason_code": "verified_change", "display_name": "not stored"}
    )
    assert result.status_code == 422
    result = await client.post(change, headers=hdr, json={"reason_code": "verified_change"})
    assert result.status_code == 200, result.text
    async with UnitOfWork(env.sessions) as uow:
        stored = await uow.session.raw.scalar(
            select(EmployerProfile).where(EmployerProfile.user_id == uid)
        )
        assert stored is not None and stored.display_name == "New Name"
        stale = await uow.session.raw.get(ProfileChangeRequest, stale_id)
        assert stale is not None
        stale.state = "submitted"
    result = await client.post(
        f"{root}/profile-change-requests/{stale_id}/approve",
        headers={**auth, "Idempotency-Key": str(uuid.uuid4())},
        json={"reason_code": "verified_change"},
    )
    assert result.status_code == 409
    async with UnitOfWork(env.sessions) as uow:
        admin = await uow.session.raw.get(AdminUser, actor)
        assert admin is not None
        admin.linked_user_id = uid
    assert (
        await client.get(f"{root}/profile-change-requests/{stale_id}", headers=auth)
    ).status_code == 403


async def test_recovery_requires_confirmed_notice_and_cooldown_then_revokes_sessions(
    admin_env: Environment,
    caplog: pytest.LogCaptureFixture,
    test_redis_url: str,
) -> None:
    from app.core.errors import Conflict, Forbidden, ServiceUnavailable, Unauthorized
    from app.core.security import hmac_sha256
    from app.core.uow import TransactionSession
    from app.db.models.identity import AuthSession, PhoneChangeRequest, RecoveryEvidence
    from app.modules.admin_console.recovery import DeliveryEvidence, Recovery
    from app.modules.auth.recovery import PhoneChangeService, recovery_old_identity

    caplog.set_level("INFO", logger="httpx")
    env = admin_env
    import redis.asyncio as redis_asyncio

    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    redis_before = {key async for key in redis_client.scan_iter(match="mokama:*")}
    from app.core.config import AppEnv

    maker, _, _ = await env.admin(enrolled=True)
    checker, _, _ = await env.admin(enrolled=True)
    maker_auth = await env.direct_session(maker)
    target, user_id, evidence_id, prior_sid = (uuid.uuid4() for _ in range(4))
    now = env.clock.now()
    seed = env.settings.otp_hmac_secret.get_secret_value()
    phone = "+916000000106"
    async with UnitOfWork(env.sessions) as uow:
        user = User(
            id=user_id,
            phone_e164="+916000000105",
            phone_verified_at=now,
            status="active",
            pin_hash="prior-credential",
        )
        uow.session.raw.add(user)
        await uow.session.flush()
        identity = recovery_old_identity(seed, user)
        uow.session.raw.add(
            PhoneChangeRequest(
                id=target,
                user_id=user_id,
                masked_target="+91******0106",
                state="under_review",
                recovery_path="lost_phone",
                old_identity_hash=identity,
                not_before=now + dt.timedelta(days=1),
                expires_at=now + dt.timedelta(days=7),
                new_phone_verified_at=now,
                target_phone_hmac=hmac_sha256(seed, phone),
                encrypted_target=env.service.cipher.encrypt(phone, f"recovery-target:{target}"),
            )
        )
        uow.session.raw.add(
            AuthSession(
                id=prior_sid,
                user_id=user_id,
                family_id=uuid.uuid4(),
                token_hash="t" * 64,
                issued_at=now,
                expires_at=now + dt.timedelta(days=10),
                auth_method="pin",
            )
        )
        await uow.session.flush()
        file = clean_file(user_id, "recovery_evidence", now, recovery=target)
        uow.session.raw.add(file)
        await uow.session.flush()
        uow.session.raw.add(
            RecoveryEvidence(
                id=evidence_id,
                request_id=target,
                user_id=user_id,
                file_id=file.id,
                doc_type="labour_card",
            )
        )
    path = f"/api/v1/admin/phone-recoveries/{target}/approve"
    result = await env.clients[0].post(
        path,
        headers={**maker_auth, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "reason_code": "synthetic_review",
            "assessed_evidence_ids": [str(evidence_id)],
            "explanation": "Synthetic comparison",
        },
    )
    assert result.status_code == 200, result.text

    class Receipts:
        result: str = "accepted"

        async def confirmed(
            self, session: TransactionSession, request_id: uuid.UUID
        ) -> DeliveryEvidence:
            return DeliveryEvidence(
                request_id,
                identity,
                f"recovery.old_phone_notice_requested:{target}",
                self.result,
                now + dt.timedelta(seconds=30),
            )

    env.clock.advance(days=1)
    maker_auth, checker_auth = await asyncio.gather(
        env.direct_session(maker), env.direct_session(checker)
    )
    a, b = (
        env.service.parse(auth["Authorization"].split()[1]) for auth in (maker_auth, checker_auth)
    )
    receipts = Receipts()
    svc = Recovery(env.service, receipts)
    approval = await svc.authorize_mutation(a, target, "synthetic_identity_review")
    with pytest.raises(Conflict):
        await svc.finalize(a, target, approval)
    with pytest.raises(Forbidden):
        await svc.authorize_mutation(a, target, "self_check", approval_id=approval)
    await svc.authorize_mutation(b, target, "independent_check", approval_id=approval)
    prod = AdminAuth(
        env.sessions,
        env.settings.model_copy(update={"app_env": AppEnv.PROD}),
        env.clock,
        HashSlots(),
    )
    with pytest.raises(ServiceUnavailable):
        await Recovery(prod, receipts).finalize(a, target, approval)
    async with UnitOfWork(env.sessions) as uow:
        request = await uow.session.raw.get(PhoneChangeRequest, target)
        assert request is not None
        request.notice_sent_at = now
    with pytest.raises(Conflict) as exc:
        await Recovery(env.service).finalize(a, target, approval)
    assert exc.value.details["reason"] == "confirmed_old_phone_notice_required"
    with pytest.raises(Conflict) as exc:
        await svc.finalize(a, target, approval)
    assert exc.value.details["reason"] == "confirmed_old_phone_notice_required"
    receipts.result = "delivered"
    with pytest.raises(Conflict) as exc:
        await svc.finalize(a, target, approval)
    assert exc.value.details["reason"] == "recovery_cooldown"
    env.clock.advance(seconds=29.999999)
    with pytest.raises(Conflict) as exc:
        await svc.finalize(a, target, approval)
    assert exc.value.details["reason"] == "recovery_cooldown"
    env.clock.advance(microseconds=1)
    async with UnitOfWork(env.sessions) as uow:
        original = await uow.session.raw.get(User, user_id)
        assert original and original.phone_verified_at
        original.phone_verified_at += dt.timedelta(seconds=1)
    with pytest.raises(Conflict) as exc:
        await svc.finalize(a, target, approval)
    assert exc.value.details["reason"] == "recovery_prerequisite_missing"
    duplicate = uuid.uuid4()
    async with UnitOfWork(env.sessions) as uow:
        original = await uow.session.raw.get(User, user_id)
        assert original
        original.phone_verified_at = now
        uow.session.raw.add(User(id=duplicate, phone_e164=phone))
    with pytest.raises(Conflict) as exc:
        await svc.finalize(a, target, approval)
    assert exc.value.details["reason"] == "phone_unavailable"
    async with UnitOfWork(env.sessions) as uow:
        conflicting = await uow.session.raw.get(User, duplicate)
        assert conflicting
        await uow.session.raw.delete(conflicting)
    outcomes = await asyncio.gather(
        svc.finalize(a, target, approval), svc.finalize(b, target, approval), return_exceptions=True
    )
    assert outcomes.count(None) == 1 and any(isinstance(outcome, Conflict) for outcome in outcomes)
    async with env.sessions() as db:
        recovered = await db.get(User, user_id)
        session = await db.get(AuthSession, prior_sid)
        row = await db.get(PhoneChangeRequest, target)
        assert (
            recovered
            and recovered.phone_e164 == phone
            and recovered.pin_hash is None
            and recovered.pin_recovery_required
        )
        assert session and session.revoke_reason == "lost_phone_recovered"
        assert row and row.state == "completed" and row.encrypted_decision_reason
        audit = (
            await db.scalars(
                select(AuditLog).where(
                    AuditLog.action == "admin.recovery_complete", AuditLog.entity_id == target
                )
            )
        ).one()
        assert audit.after == {"state": "completed", "approval_id": str(approval)}
        from app.db.models.trust_ops import OutboxEvent

        outbox = (
            await db.scalars(select(OutboxEvent).where(OutboxEvent.aggregate_id == target))
        ).all()
        assert {event.event_key for event in outbox} == {
            f"recovery.old_phone_notice_requested:{target}",
            f"recovery.completed:{target}",
        }
        assert len(outbox) == 2 and all(
            phone not in str(event.payload) and "Synthetic comparison" not in str(event.payload)
            for event in outbox
        )
        # These methods need no OTP provider: the request state itself invalidates the capability.
        phone_service = PhoneChangeService(env.sessions, None, seed, env.clock, None)  # type: ignore[arg-type]
        capability = phone_service._recovery_capability(row)
    with pytest.raises(Unauthorized):
        await phone_service.recovery_request(target, capability)
    async with env.sessions() as db:
        from app.db.models.idempotency import IdempotencyKey

        replays = (
            await db.scalars(select(IdempotencyKey).where(IdempotencyKey.user_id == maker))
        ).all()
        assert len(replays) == 1
        assert replays[0].response_body == {"id": str(target), "state": "approved"}
        assert "Synthetic comparison" not in row.encrypted_decision_reason
    logs = caplog.text
    assert "HTTP Request" in logs and "/phone-recoveries/" in logs
    for secret in (phone, "Synthetic comparison", maker_auth["Authorization"].split()[1], PASSWORD):
        assert secret not in logs

    # Inspect only keys newly produced during this synthetic workflow; do not
    # clear or mutate the shared Redis test namespace.
    redis_after = {key async for key in redis_client.scan_iter(match="mokama:*")}
    sensitive_values = (
        phone,
        "Synthetic comparison",
        str(target),
        str(evidence_id),
        maker_auth["Authorization"].split()[1],
    )
    try:
        for key in redis_after - redis_before:
            value_type = await redis_client.type(key)
            if value_type == "string":
                values: list[str] = [str(await redis_client.get(key))]
            elif value_type == "hash":
                values = [
                    str(item) for pair in (await redis_client.hgetall(key)).items() for item in pair
                ]
            elif value_type == "list":
                values = [str(item) for item in await redis_client.lrange(key, 0, -1)]
            elif value_type == "set":
                values = [str(item) for item in await redis_client.smembers(key)]
            elif value_type == "zset":
                values = [str(item) for item in await redis_client.zrange(key, 0, -1)]
            else:
                values = []
            persisted = f"{key} {' '.join(values)}"
            assert all(secret not in persisted for secret in sensitive_values)
    finally:
        await redis_client.aclose()


async def test_every_protected_route_checks_current_permission(admin_env: Environment) -> None:
    env = admin_env
    client = env.clients[0]
    paths = create_app(env.settings).openapi()["paths"]
    known_public = {"login", "2fa", "2fa/setup", "2fa/confirm", "refresh"}
    from app.modules.admin_console.repository import QUEUES

    permissions = {
        "support": {"auth"},
        # "workers" is the Prompt 11 matching debug mirror (review.standard):
        # reviewers see it, support never does.
        "moderator": {
            "auth",
            "honour",
            "workers",
            "disputes",
            # Prompt 19 (D-16-P): attendance findings are reviewer-level adjudication records.
            # Proposals and decisions pass the disputes.manage dependency; a moderator's approval
            # is still refused by the service (403 checker_requires_super_admin).
            "hourly-sessions",
            "attendance-findings",
            *(set(QUEUES) - {"phone-recoveries"}),
        },
        "super_admin": {
            "auth",
            "admin-users",
            "settings",
            "honour",
            "workers",
            "payments",
            "disputes",
            "hourly-sessions",
            "attendance-findings",
            # Prompt 18 operations console (D-18-A/G): super_admin holds
            # every permission behind these sections, including the
            # super_admin-only delete / data-request manage / audit read.
            "dashboard",
            "stats",
            "ai",
            # Prompt 19 §5D: UNKNOWN reservation reconciliation (AI_RECONCILE, super_admin only).
            "ai-accounting",
            "users",
            "jobs",
            "reports",
            "risk-flags",
            "data-requests",
            "audit-log",
            "audit-log.csv",
            *QUEUES,
        },
    }
    random_id = str(uuid.uuid4())
    for role, allowed in permissions.items():
        actor, _, _ = await env.admin(role, enrolled=True)
        auth = await env.direct_session(actor)
        for template, methods in paths.items():
            if not template.startswith("/api/v1/admin/"):
                continue
            section, _, suffix = template.removeprefix("/api/v1/admin/").partition("/")
            if section == "auth" and suffix in known_public:
                continue
            path = template.replace("{key}", "REQUEST_TTL_SECONDS").replace("{action}", "approve")
            path = path.replace("{decision}", "approve")
            for name in [
                "target",
                "evidence_id",
                "approval_id",
                "sid",
                "appeal_id",
                "tranche_id",
                "operation_id",
                # Prompt 18 operations console path params.
                "user_id",
                "job_id",
                "report_id",
                "flag_id",
                "request_id",
                "item_id",
            ]:
                path = path.replace("{" + name + "}", random_id)
            for method in methods:
                # Use a fresh session for the logout operations.
                if section == "auth" and suffix in {"logout", "logout-all"}:
                    auth = await env.direct_session(actor)
                response = await client.request(method, path, headers=auth, json={})
                assert response.status_code != 401, (role, method, path, response.text)
                permitted = (
                    section in allowed
                    or (
                        section == "payments"
                        and method == "get"
                        and role in {"support", "moderator"}
                    )
                    # Prompt 17: support holds the read-only disputes
                    # permission (masked queue/detail/alerts) but never the
                    # management permission behind mutations.
                    or (section == "disputes" and method == "get" and role == "support")
                    # Prompt 18 (D-18-A/G) operations console reach.
                    or (section in {"dashboard", "stats"} and method == "get")
                    or (section == "ai" and role in {"moderator", "super_admin"})
                    or (
                        # §10/E-16: consolidated support-queue is a GET-only
                        # read surface visible to every admin role (kinds are
                        # permission-filtered inside the endpoint).
                        # §14C: data-requests left this list — the queue is
                        # super_admin-only (DATA_REQUESTS_MANAGE); super_admin
                        # reaches it via `section in allowed` above.
                        section
                        in {
                            "users",
                            "jobs",
                            "reports",
                            "risk-flags",
                            "support-queue",
                        }
                        and method == "get"
                    )
                    or (
                        section == "users"
                        and method == "post"
                        and role == "moderator"
                        and "delete" not in suffix
                    )
                    or (
                        section in {"jobs", "reports", "risk-flags"}
                        and method == "post"
                        and role in {"moderator", "super_admin"}
                    )
                )
                assert (response.status_code != 403) == permitted, (
                    role,
                    method,
                    path,
                    response.text,
                )
                assert response.headers["cache-control"] == "no-store"
                if section == "auth" and suffix in {"logout", "logout-all"}:
                    assert response.status_code == 204
                    auth = await env.direct_session(actor)
    await _payment_writes_require_current_role_and_recent_authentication(env)


async def _payment_writes_require_current_role_and_recent_authentication(
    env: Environment,
) -> None:
    client = env.clients[0]
    actor, _, _ = await env.admin("super_admin", enrolled=True)
    target = str(uuid.uuid4())
    headers_without_recent = await env.direct_session(actor, recent=False)
    recent_headers = await env.direct_session(actor)
    paths = [
        (
            f"/api/v1/admin/payments/tranches/{target}/manual",
            {"kind": "release", "amount_paise": 1, "reason": "review"},
        ),
        (
            f"/api/v1/admin/payments/approvals/{target}/approve",
            {"kind": "release", "amount_paise": 1, "reason": "review"},
        ),
        (f"/api/v1/admin/payments/operations/{target}/retry", {"reason": "review"}),
    ]
    for path, body in paths:
        key = {"Idempotency-Key": str(uuid.uuid4())}
        denied = await client.post(path, headers={**headers_without_recent, **key}, json=body)
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["details"]["reason"] == "recent_totp_required"
        allowed = await client.post(path, headers={**recent_headers, **key}, json=body)
        assert allowed.status_code == 404, allowed.text
    assert (
        await client.get("/api/v1/admin/payments/stuck", headers=headers_without_recent)
    ).status_code == 200
    async with UnitOfWork(env.sessions) as uow:
        row = await uow.session.raw.get_one(AdminUser, actor)
        row.role = "support"
    denied = await client.post(
        paths[0][0],
        headers={**recent_headers, "Idempotency-Key": str(uuid.uuid4())},
        json=paths[0][1],
    )
    assert denied.status_code == 403, denied.text


@pytest.mark.parametrize("route", ["manual", "decision", "retry"])
@pytest.mark.parametrize("change", ["revoked", "stale_totp"])
async def test_payment_admin_reauth_is_rechecked_inside_the_mutation_transaction(
    admin_env: Environment, monkeypatch: Any, route: str, change: str
) -> None:
    from app.core.idempotency import IdempotencyContext

    env = admin_env
    actor, _, _ = await env.admin(enrolled=True)
    auth = await env.direct_session(actor)
    session_id = env.service.parse(auth["Authorization"].removeprefix("Bearer ")).session
    target = str(uuid.uuid4())
    paths = {
        "manual": (
            f"/api/v1/admin/payments/tranches/{target}/manual",
            {"kind": "release", "amount_paise": 1, "reason": "review"},
        ),
        "decision": (
            f"/api/v1/admin/payments/approvals/{target}/approve",
            {"kind": "release", "amount_paise": 1, "reason": "review"},
        ),
        "retry": (f"/api/v1/admin/payments/operations/{target}/retry", {"reason": "review"}),
    }
    original = IdempotencyContext.execute
    changed = False

    async def change_after_outer_authorization(context: Any, **kwargs: Any) -> Any:
        nonlocal changed
        if context.route.startswith("admin.payments."):
            changed = True
            async with UnitOfWork(env.sessions) as uow:
                row = await uow.session.raw.get_one(AdminSession, session_id)
                if change == "revoked":
                    row.revoked_at = env.clock.now()
                else:
                    row.recent_totp_at = env.clock.now() - dt.timedelta(minutes=5)
        return await original(context, **kwargs)

    monkeypatch.setattr(IdempotencyContext, "execute", change_after_outer_authorization)
    path, body = paths[route]
    response = await env.clients[0].post(
        path, headers={**auth, "Idempotency-Key": str(uuid.uuid4())}, json=body
    )
    assert changed
    if change == "revoked":
        assert response.status_code == 401, response.text
    else:
        assert response.status_code == 403, response.text
        assert response.json()["error"]["details"]["reason"] == "recent_totp_required"


async def test_payment_admin_audit_failure_rolls_back_financial_effects(
    admin_env: Environment, tmp_path: Any, monkeypatch: Any
) -> None:
    from app.core.errors import Conflict
    from app.db.models.identity import AdminActionApproval
    from app.db.models.payments import PaymentOperation
    from app.db.models.trust_ops import OutboxEvent
    from app.modules.payments import admin as payments_admin

    from tests.integration.test_escrow_lifecycle import booking, capture, ready, settings_for

    env = admin_env
    settings = settings_for(env.settings, tmp_path)
    ids = await booking(env.sessions, env.clock, wage=1000)
    initial = await ready(env.sessions, settings, env.clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(env.sessions, settings, env.clock, ids, tranche, 1000)
    actor, _, _ = await env.admin(enrolled=True)
    auth = await env.direct_session(actor)

    def fail_audit(*args: Any, **kwargs: Any) -> None:
        raise Conflict(details={"reason": "audit_failure_injected"})

    monkeypatch.setattr(payments_admin, "audit", fail_audit)
    response = await env.clients[0].post(
        f"/api/v1/admin/payments/tranches/{tranche}/manual",
        headers={**auth, "Idempotency-Key": str(uuid.uuid4())},
        json={"kind": "release", "amount_paise": 100, "reason": "rollback evidence"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["details"]["reason"] == "audit_failure_injected"
    async with UnitOfWork(env.sessions) as uow:
        assert (
            not (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
                )
            )
            .scalars()
            .all()
        )
        assert (
            not (
                await uow.session.execute(
                    select(AdminActionApproval).where(AdminActionApproval.target_id == tranche)
                )
            )
            .scalars()
            .all()
        )
        assert (
            not (
                await uow.session.execute(
                    select(AuditLog).where(AuditLog.action == "payment.operation_reserved")
                )
            )
            .scalars()
            .all()
        )
        assert (
            not (
                await uow.session.execute(
                    select(OutboxEvent).where(
                        OutboxEvent.event_type == "escrow.settlement_requested"
                    )
                )
            )
            .scalars()
            .all()
        )


async def test_absolute_family_expiry_and_access_expiry(admin_env: Environment) -> None:
    env = admin_env
    first, second = env.clients
    actor, email, secret = await env.admin(enrolled=True)
    challenge = await initiate(first, email)
    response = await first.post(
        f"{PREFIX}/2fa",
        json={"challenge_id": challenge, "code": pyotp.TOTP(secret).at(env.clock.now())},
    )
    assert response.status_code == 200
    pair = response.json()
    cutoff = env.clock.now().replace(microsecond=0) + dt.timedelta(seconds=900)
    env.clock.set(cutoff - dt.timedelta(seconds=1))
    assert (await second.get(f"{PREFIX}/sessions", headers=headers(pair))).status_code == 200
    env.clock.set(cutoff)
    assert (await second.get(f"{PREFIX}/sessions", headers=headers(pair))).status_code == 401
    async with UnitOfWork(env.sessions) as uow:
        row = (
            await uow.session.raw.scalars(
                select(AdminSession).where(AdminSession.admin_id == actor)
            )
        ).one()
        assert row.expires_at - row.issued_at == dt.timedelta(days=30)
        env.clock.set(row.expires_at - dt.timedelta(seconds=2))
        row.last_activity_at = env.clock.now()
    rotated = await second.post(f"{PREFIX}/refresh", json={"refresh_token": pair["refresh_token"]})
    assert rotated.status_code == 200 and rotated.json()["expires_in"] == 2
    env.clock.advance(seconds=2)
    assert (
        await first.post(
            f"{PREFIX}/refresh", json={"refresh_token": rotated.json()["refresh_token"]}
        )
    ).status_code == 401


async def test_expired_maker_approval_and_current_role(admin_env: Environment) -> None:
    env = admin_env
    from app.db.models.identity import AdminActionApproval

    first, second = env.clients
    maker, _, _ = await env.admin(enrolled=True)
    checker, _, _ = await env.admin(enrolled=True)
    target, _, _ = await env.admin("support", enrolled=True)
    auth_a, auth_b = await asyncio.gather(env.direct_session(maker), env.direct_session(checker))
    path = f"/api/v1/admin/admin-users/{target}/role-grants"
    body = {"role": "moderator", "reason_code": "pilot_review"}
    pending = await first.post(path, json=body, headers=auth_a)
    assert pending.status_code == 201
    approval = uuid.UUID(pending.json()["id"])
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError, match="invalid administrator approval transition"):
        async with UnitOfWork(env.sessions) as uow:
            row = await uow.session.raw.get(AdminActionApproval, approval)
            assert row is not None
            row.reason = "tamper"
    env.clock.advance(seconds=1800)
    auth_b = await env.direct_session(checker)
    assert (
        await second.post(f"{path}/{approval}/approve", json=body, headers=auth_b)
    ).status_code == 409
    async with UnitOfWork(env.sessions) as uow:
        admin = await uow.session.raw.get(AdminUser, checker)
        assert admin is not None
        admin.role = "support"
    assert (await second.get("/api/v1/admin/settings", headers=auth_b)).status_code == 403
    assert (await second.get(f"{PREFIX}/sessions", headers=auth_b)).status_code == 200


async def test_bootstrap_and_enrollment_challenge_expire_at_cutoff(admin_env: Environment) -> None:
    from app.core.security import sha256_hex

    env = admin_env
    first, second = env.clients
    expired, expired_email, _ = await env.admin("support")
    expiring, expiring_email, _ = await env.admin("support")
    token, token_two = generate_token(), generate_token()
    async with UnitOfWork(env.sessions) as uow:
        for actor, secret, seconds in [(expired, token, 0), (expiring, token_two, 300)]:
            admin = await uow.session.raw.get(AdminUser, actor)
            assert admin
            admin.bootstrap_hash = sha256_hex(secret)
            admin.bootstrap_expires_at = env.clock.now() + dt.timedelta(seconds=seconds)
    assert (
        await first.post(f"{PREFIX}/login", json={"email": expired_email, "password": token})
    ).status_code == 401
    challenge = await initiate(first, expiring_email, token_two)
    env.clock.advance(seconds=299)
    assert (
        await second.post(f"{PREFIX}/2fa/setup", json={"challenge_id": challenge})
    ).status_code == 200
    env.clock.advance(seconds=1)
    assert (
        await first.post(f"{PREFIX}/2fa/setup", json={"challenge_id": challenge})
    ).status_code == 401


async def test_operator_bootstrap_is_serialized_and_permanently_retires(
    admin_env: Environment,
) -> None:
    from app.core.errors import Conflict
    from app.modules.admin_auth.bootstrap import apply_operator_change

    env = admin_env
    settings = env.settings.model_copy(update={"migration_database_url": env.settings.database_url})
    digest = hash_password(PASSWORD)
    await apply_operator_change(settings, False, "first@example.test", "First Admin", digest, None)
    await env.admin("support")
    results = await asyncio.gather(
        apply_operator_change(settings, False, "second@example.test", "Second Admin", digest, None),
        apply_operator_change(settings, False, "other@example.test", "Other Admin", digest, None),
        return_exceptions=True,
    )
    assert results.count(None) == 1 and any(isinstance(result, Conflict) for result in results)
    async with UnitOfWork(env.sessions) as uow:
        admins = (
            await uow.session.raw.scalars(select(AdminUser).where(AdminUser.role == "super_admin"))
        ).all()
        assert len(admins) == 2 and all(not admin.totp_enabled for admin in admins)
        admins[
            1
        ].role = "support"  # Even an operator demotion cannot reopen installation bootstrap.
    with pytest.raises(Conflict):
        await apply_operator_change(
            settings, False, "replacement@example.test", "Replacement", digest, None
        )
    async with env.sessions() as db:
        events = (
            await db.scalars(select(AuditLog).where(AuditLog.action == "admin.operator_bootstrap"))
        ).all()
        assert len(events) == 2 and len({event.entity_id for event in events}) == 2


async def test_manage_accounts_never_discloses_secrets_and_revokes_target_session(
    admin_env: Environment,
) -> None:
    env = admin_env
    admin, email, _ = await env.admin(enrolled=True)
    target, support_email, otp = await env.admin("support", enrolled=True)
    root, target_auth = await asyncio.gather(env.direct_session(admin), env.direct_session(target))
    first, second = env.clients
    collection = "/api/v1/admin/admin-users"
    item = f"{collection}/{target}"
    result = await first.get(collection, headers=root)
    assert result.status_code == 200
    assert {member["email"] for member in result.json()["items"]} == {email, support_email}
    for name in ("password_hash", "totp_secret", "bootstrap_hash", otp, "challenges"):
        assert name not in result.text
    assert (await second.get(item, headers=root)).json()["id"] == str(target)
    assert (
        await first.post(
            collection,
            headers=root,
            json={
                "email": support_email.upper(),
                "full_name": "Duplicate Admin",
                "reason_code": "duplicate",
            },
        )
    ).status_code == 409
    for role in ("moderator", "super_admin"):
        assert (
            await second.patch(item, headers=root, json={"role": role, "reason_code": "staffing"})
        ).status_code == 403
    result = await first.patch(
        item, headers=root, json={"full_name": "Updated Name", "reason_code": "name_change"}
    )
    assert result.status_code == 200 and result.json()["full_name"] == "Updated Name"
    assert (
        await first.post(
            f"{collection}/{admin}/disable", headers=root, json={"reason_code": "self_change"}
        )
    ).status_code == 403
    sid = env.service.parse(target_auth["Authorization"].split()[1]).session
    assert (await first.delete(f"{PREFIX}/sessions/{sid}", headers=root)).status_code == 404
    assert (await second.delete(f"{PREFIX}/sessions/{sid}", headers=target_auth)).status_code == 204
    assert (await second.get(f"{PREFIX}/sessions", headers=target_auth)).status_code == 401
    for action, status in [("disable", "disabled"), ("enable", "active")]:
        result = await first.post(
            f"{item}/{action}", headers=root, json={"reason_code": "staffing"}
        )
        assert result.status_code == 200 and result.json()["status"] == status
    assert (await second.get(f"{PREFIX}/sessions", headers=target_auth)).status_code == 401
    assert await initiate(second, support_email)


async def test_queue_signed_cursor_risk_age_and_overdue_scope(admin_env: Environment) -> None:
    from app.core.uow import TransactionSession
    from app.db.models.identity import ApprovalRequest
    from app.db.models.trust_ops import RiskFlag
    from app.modules.admin_console.repository import overdue_approvals

    env = admin_env
    actor, _, _ = await env.admin("moderator", enrolled=True)
    pending, later, worker, first_id, second_id = (uuid.uuid4() for _ in range(5))
    now = env.clock.now()
    async with UnitOfWork(env.sessions) as uow:
        uow.session.raw.add_all(
            [
                User(id=pending, phone_e164="+916000000111"),
                User(id=later, phone_e164="+916000000112"),
                User(id=worker, phone_e164="+916000000113"),
            ]
        )
        await uow.session.flush()
        uow.session.raw.add_all(
            [
                ApprovalRequest(
                    id=first_id,
                    user_id=pending,
                    role="employer",
                    state="submitted",
                    proposed_fields={"profile_id": str(uuid.uuid4())},
                    due_at=now,
                    submitted_at=now - dt.timedelta(days=1),
                ),
                ApprovalRequest(
                    id=second_id,
                    user_id=later,
                    role="employer",
                    state="submitted",
                    proposed_fields={"profile_id": str(uuid.uuid4())},
                    due_at=now + dt.timedelta(days=1),
                    submitted_at=now - dt.timedelta(hours=1),
                ),
                ApprovalRequest(
                    user_id=worker,
                    role="worker",
                    state="submitted",
                    submitted_at=now,
                    proposed_fields={"profile_id": str(uuid.uuid4())},
                ),
                RiskFlag(user_id=pending, flag_type="duplicate_document", score=15),
            ]
        )
    client = env.clients[0]
    auth = await env.direct_session(actor)
    url = "/api/v1/admin/approvals"
    result = await client.get(url, headers=auth, params={"limit": 1, "role": "employer"})
    assert result.status_code == 200 and len(result.json()["items"]) == 1
    cursor = result.json()["next_cursor"]
    assert cursor
    result_two = await client.get(
        url, headers=auth, params={"limit": 1, "role": "employer", "cursor": cursor}
    )
    assert result_two.status_code == 200 and result_two.json()["next_cursor"] is None
    assert {result.json()["items"][0]["id"], result_two.json()["items"][0]["id"]} == {
        str(first_id),
        str(second_id),
    }
    changed_query = await client.get(url, headers=auth, params={"role": "worker", "cursor": cursor})
    assert changed_query.status_code == 400
    result = await client.get(
        url, headers=auth, params={"role": "employer", "older_seconds": 7200, "flagged": "true"}
    )
    assert [item["id"] for item in result.json()["items"]] == [str(first_id)]
    result = await client.get(url, headers=auth, params={"role": "employer", "flagged": "false"})
    assert [item["id"] for item in result.json()["items"]] == [str(second_id)]
    async with env.sessions() as db:
        rows = await TransactionSession(db).execute(overdue_approvals(now))
        assert [row.id for row in rows.scalars()] == [first_id]


async def test_unusable_super_admin_cannot_replace_last_usable_admin(
    admin_env: Environment,
) -> None:
    env = admin_env
    actor, _, _ = await env.admin(enrolled=True)
    other, _, _ = await env.admin(enrolled=True)
    auth = await env.direct_session(actor)
    path = f"/api/v1/admin/admin-users/{actor}"
    other_auth = await env.direct_session(other)
    async with env.sessions() as db:
        original = await db.get(AdminUser, other)
        assert original is not None
        digest, secret = original.password_hash, original.totp_secret_encrypted
    for update in (
        {"totp_enabled": False},
        {"status": "disabled"},
        {"totp_secret_encrypted": None},
        {"totp_secret_encrypted": "wrong-key-or-corrupt-envelope"},
        {"password_hash": "not-argon2"},
        {"locked_until": env.clock.now() + dt.timedelta(minutes=15)},
    ):
        # Acting via this admin's still-live session, the other unusable account is the caller.
        # A disabled/un-enrolled caller fails authentication before the last-admin check.
        async with UnitOfWork(env.sessions) as uow:
            row = await uow.session.raw.get(AdminUser, other)
            assert row is not None
            row.password_hash, row.totp_secret_encrypted = digest, secret
            row.totp_enabled, row.status, row.locked_until = True, "active", None
            for key, value in update.items():
                setattr(row, key, value)
        result = await env.clients[1].patch(
            path, headers=other_auth, json={"role": "support", "reason_code": "staffing"}
        )
        assert result.status_code == (401 if {"status", "totp_enabled"} & update.keys() else 409)
    assert (await env.clients[0].get(path, headers=auth)).json()["role"] == "super_admin"


async def test_factor_attempt_limit_generation_and_session_bound_step_up(
    admin_env: Environment,
) -> None:
    env = admin_env
    first, second = env.clients
    actor, email, _ = await env.admin()
    pair, totp = await enroll(env, await initiate(first, email))
    before = await initiate(first, email)
    env.clock.advance(seconds=30)
    proof = {"password": PASSWORD, "code": totp.at(env.clock.now())}
    assert (
        await first.post(f"{PREFIX}/reauth", headers=headers(pair), json=proof)
    ).status_code == 204
    refresh = await second.post(f"{PREFIX}/refresh", json={"refresh_token": pair["refresh_token"]})
    assert refresh.status_code == 200 and refresh.headers["cache-control"] == "no-store"
    change = f"{PREFIX}/password/change"
    password = {"new_password": "updated independent test passphrase"}
    assert (
        await second.post(change, headers=headers(refresh.json()), json=password)
    ).status_code == 403
    backup = await second.post(
        f"{PREFIX}/2fa",
        json={"challenge_id": before, "code": pair["backup_codes"][0], "backup": True},
    )
    assert backup.status_code == 200
    assert (
        await second.post(change, headers=headers(backup.json()), json=password)
    ).status_code == 403
    outstanding = await initiate(first, email)
    env.clock.advance(seconds=30)
    proof["code"] = totp.at(env.clock.now())
    assert (
        await second.post(f"{PREFIX}/reauth", headers=headers(backup.json()), json=proof)
    ).status_code == 204
    assert (
        await second.post(change, headers=headers(backup.json()), json=password)
    ).status_code == 204
    env.clock.advance(seconds=30)
    valid_code = totp.at(env.clock.now())
    assert (
        await first.post(f"{PREFIX}/2fa", json={"challenge_id": outstanding, "code": valid_code})
    ).status_code == 401
    challenge = await initiate(first, email, password["new_password"])
    for client in (first, second, first, second, first):
        result = await client.post(
            f"{PREFIX}/2fa", json={"challenge_id": challenge, "code": "invalid"}
        )
        assert result.status_code == 401
    assert (
        await second.post(f"{PREFIX}/2fa", json={"challenge_id": challenge, "code": valid_code})
    ).status_code == 401
    async with env.sessions() as db:
        row = await db.get(AdminUser, actor)
        assert row and row.failed_login_count == 5 and not row.challenges
        assert row.locked_until == env.clock.now() + dt.timedelta(minutes=15)


async def test_review_producer_commits_events_atomically_and_preserves_distinct_lifecycle_ids(
    admin_env: Environment,
    monkeypatch: pytest.MonkeyPatch,
    test_redis_url: str,
) -> None:
    import redis.asyncio as redis_asyncio
    from app.core.errors import Conflict
    from app.db.models.identity import (
        ApprovalRequest,
        EmployerProfile,
        UserRoleAssignment,
        WorkerProfile,
    )
    from app.db.models.trust_ops import Notification, NotificationDelivery, OutboxEvent
    from app.modules.admin_console import repository as reviews_repository
    from app.workers.outbox_publisher import OutboxPublisher

    env = admin_env
    reviewer, _, _ = await env.admin("moderator", enrolled=True)
    auth = await env.direct_session(reviewer)
    user_id = uuid.uuid4()
    request_ids = (uuid.uuid4(), uuid.uuid4())
    now = env.clock.now()
    async with UnitOfWork(env.sessions) as uow:
        user = User(
            id=user_id,
            phone_e164="+916000008101",
            phone_verified_at=now,
            status="under_review",
        )
        uow.session.raw.add(user)
        await uow.session.flush()
        worker_profile = WorkerProfile(user_id=user_id)
        employer_profile = EmployerProfile(user_id=user_id)
        uow.session.raw.add_all(
            [
                UserRoleAssignment(user_id=user_id, role="worker", role_status="under_review"),
                UserRoleAssignment(user_id=user_id, role="employer", role_status="under_review"),
                worker_profile,
                employer_profile,
            ]
        )
        await uow.session.flush()
        uow.session.raw.add_all(
            [
                ApprovalRequest(
                    id=request_ids[0],
                    user_id=user_id,
                    role="worker",
                    state="submitted",
                    proposed_fields={"profile_id": str(worker_profile.id)},
                    due_at=now + dt.timedelta(days=1),
                ),
                ApprovalRequest(
                    id=request_ids[1],
                    user_id=user_id,
                    role="employer",
                    state="submitted",
                    proposed_fields={"profile_id": str(employer_profile.id)},
                    due_at=now + dt.timedelta(days=1),
                ),
            ]
        )

    original_outbox = reviews_repository.outbox

    def fail_required_event(*args: Any, **kwargs: Any) -> None:
        raise Conflict(details={"reason": "event_intent_unavailable"})

    monkeypatch.setattr(reviews_repository, "outbox", fail_required_event)
    failed = await env.clients[0].post(
        f"/api/v1/admin/approvals/{request_ids[0]}/reject",
        headers={**auth, "Idempotency-Key": str(uuid.uuid4())},
        json={"reason_code": "incomplete_profile"},
    )
    assert failed.status_code == 409
    async with UnitOfWork(env.sessions) as uow:
        request = await uow.session.raw.get(ApprovalRequest, request_ids[0])
        current_user = await uow.session.raw.get(User, user_id)
        assert request is not None and request.state == "submitted"
        assert current_user is not None and current_user.status == "under_review"
        assert (
            await uow.session.raw.scalar(
                select(OutboxEvent.id).where(OutboxEvent.aggregate_id == request_ids[0])
            )
            is None
        )

    monkeypatch.setattr(reviews_repository, "outbox", original_outbox)
    for request_id in request_ids:
        response = await env.clients[0].post(
            f"/api/v1/admin/approvals/{request_id}/reject",
            headers={**auth, "Idempotency-Key": str(uuid.uuid4())},
            json={"reason_code": "incomplete_profile"},
        )
        assert response.status_code == 200, response.text

    expected_keys = {f"account_rejected:{request_id}" for request_id in request_ids}
    async with UnitOfWork(env.sessions) as uow:
        events = list(
            (
                await uow.session.raw.scalars(
                    select(OutboxEvent).where(OutboxEvent.aggregate_type == "approvals")
                )
            ).all()
        )
    assert {event.event_key for event in events} == expected_keys

    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    try:
        publisher = OutboxPublisher(env.sessions, env.settings, env.clock, redis_client)
        assert await publisher.run_once(batch_size=10) == {
            "claimed": 2,
            "processed": 2,
            "failed": 0,
        }
        async with UnitOfWork(env.sessions) as uow:
            notifications = list(
                (
                    await uow.session.raw.scalars(
                        select(Notification).where(Notification.user_id == user_id)
                    )
                ).all()
            )
            first_event = await uow.session.raw.scalar(
                select(OutboxEvent).where(
                    OutboxEvent.event_key == f"account_rejected:{request_ids[0]}"
                )
            )
            assert first_event is not None
            first_event.status = "pending"
            first_event.published_at = None
            first_event.next_attempt_at = env.clock.now()
        assert len(notifications) == 2
        assert await publisher.run_once(batch_size=1) == {
            "claimed": 1,
            "processed": 1,
            "failed": 0,
        }
    finally:
        await redis_client.aclose()

    async with UnitOfWork(env.sessions) as uow:
        notifications = list(
            (
                await uow.session.raw.scalars(
                    select(Notification).where(Notification.user_id == user_id)
                )
            ).all()
        )
        deliveries = list(
            (
                await uow.session.raw.scalars(
                    select(NotificationDelivery).where(
                        NotificationDelivery.notification_id.in_(
                            [item.id for item in notifications]
                        )
                    )
                )
            ).all()
        )
    assert len(notifications) == 2
    assert {item.role_context for item in notifications} == {"worker", "employer"}
    assert len(deliveries) == 2 and {item.operation_key for item in deliveries} == {
        f"notification:{item.id}:in_app" for item in notifications
    }


async def test_backup_code_session_cannot_satisfy_recent_totp_for_honour_adjust(
    admin_env: Environment,
) -> None:
    """A backup-code login session has no recent TOTP state and must be denied
    the recent-proof admin adjustment; the identical adjustment succeeds with
    real recent TOTP state."""
    from app.db.models.identity import UserRoleAssignment, WorkerProfile
    from app.modules.reference.seed import run_seed

    env = admin_env
    await run_seed(env.sessions)
    left = env.clients[0]
    admin_id, email, _ = await env.admin()
    challenge = await initiate(left, email)
    pair, _ = await enroll(env, challenge)
    backup_challenge = await initiate(left, email)
    backup_login = await left.post(
        f"{PREFIX}/2fa",
        json={"challenge_id": backup_challenge, "code": pair["backup_codes"][0], "backup": True},
    )
    assert backup_login.status_code == 200, backup_login.text
    backup_pair = dict(backup_login.json())

    user_id = uuid.uuid4()
    async with UnitOfWork(env.sessions) as uow:
        uow.session.raw.add(
            User(
                id=user_id,
                phone_e164="+916000000123",
                phone_verified_at=env.clock.now(),
                language="en",
            )
        )
        await uow.session.flush()
        uow.session.raw.add(UserRoleAssignment(user_id=user_id, role="worker"))
        uow.session.raw.add(WorkerProfile(user_id=user_id, honour_score=50, honour_label="Average"))
    body = {
        "user_id": str(user_id),
        "role": "worker",
        "delta": 5,
        "reason": "backup code proof check",
        "operation_ref": "backupproof01",
    }

    backup_headers = {**headers(backup_pair), "idempotency-key": "backup-key-1"}
    denied = await left.post("/api/v1/admin/honour/adjust", json=body, headers=backup_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["details"] == {"reason": "recent_totp_required"}

    fresh_headers = {
        **await env.direct_session(admin_id, recent=True),
        "idempotency-key": "backup-key-2",
    }
    allowed = await left.post("/api/v1/admin/honour/adjust", json=body, headers=fresh_headers)
    assert allowed.status_code == 201, allowed.text
    async with UnitOfWork(env.sessions) as uow:
        profile = (
            await uow.session.raw.execute(
                select(WorkerProfile).where(WorkerProfile.user_id == user_id)
            )
        ).scalar_one()
        assert profile.honour_score == 55
