"""Prompt 18 corrective gate §5: suspension + restricted reauthentication
lifecycle over real HTTP OTP authentication.

Proves the OD-8 contract end to end: suspension revokes every session
family (access *and* refresh die), a suspended phone-verified user can
freshly authenticate only into a *restricted* session (0010 marker),
restricted refresh rotation survives access expiry, and restoring the
account never upgrades an old restricted token — only a fresh ordinary
login regains full privileges. Deleted and phone-unverified suspended
accounts can never authenticate.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from base64 import urlsafe_b64encode
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from app.core.clock import FrozenClock, SystemClock
from app.core.config import AppEnv, Settings
from app.core.db import create_sessionmaker
from app.core.ratelimit import RateLimiter
from app.core.redis import SlidingWindowLimiter, create_redis
from app.core.uow import UnitOfWork
from app.db.models.identity import AdminUser, AuthSession, User
from app.main import create_app
from app.modules.admin_console import operations
from app.modules.auth.otp import DeliveryReceipt, OtpService
from app.modules.reference.seed import run_seed
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from tests.support import unique_test_peer

pytestmark = pytest.mark.integration


class _SettingsService:
    async def get_fresh(self, key: str) -> int:
        return {
            "OTP_TTL_SECONDS": 300,
            "OTP_MAX_ATTEMPTS": 5,
            "OTP_RESEND_COOLDOWN_SECONDS": 1,
            "OTP_SENDS_PER_HOUR_PER_PHONE": 20,
            "OTP_SENDS_PER_HOUR_PER_IP": 60,
            "OTP_SENDS_PER_DAY_PER_DEVICE": 500,
            "PIN_LENGTH": 6,
            "PIN_MAX_FAILURES": 5,
            "PIN_LOCKOUT_SECONDS": 900,
        }[key]


class _Sender:
    def __init__(self) -> None:
        self.code: str | None = None

    async def send(self, *, phone_e164: str, code: str, purpose: str) -> DeliveryReceipt:
        self.code = code
        return DeliveryReceipt(accepted=True, message_id="fixture-accepted")


class _Captcha:
    async def verify(self, token: str, remote_ip: str) -> bool:
        return True


@dataclass
class LifecycleEnv:
    settings: Settings
    clock: FrozenClock
    sessions: Any
    client: httpx.AsyncClient
    sender: _Sender
    ip: str
    last_send_at: dict[str, float]

    def bearer(self, tokens: dict[str, str]) -> dict[str, str]:
        return {"Authorization": f"Bearer {tokens['access_token']}"}

    async def login(
        self, phone: str, *, purpose: str = "login", role_intent: str | None = None
    ) -> httpx.Response:
        body: dict[str, Any] = {
            "phone": phone,
            "purpose": purpose,
            "captcha_token": "synthetic-captcha-token",
        }
        if role_intent:
            body["role_intent"] = role_intent
        # OTP resend cooldown is per-phone in real time (stub: 1s); space
        # same-phone sends deterministically instead of racing the window.
        previous = self.last_send_at.get(phone)
        if previous is not None:
            wait = 1.05 - (time.monotonic() - previous)
            if wait > 0:
                await asyncio.sleep(wait)
        self.last_send_at[phone] = time.monotonic()
        sent = await self.client.post("/api/v1/auth/otp/send", json=body)
        assert sent.status_code == 202, sent.text
        code = self.sender.code
        assert code is not None
        verify_body: dict[str, Any] = {
            "phone": phone,
            "purpose": purpose,
            "challenge_id": sent.json()["challenge_id"],
            "code": code,
        }
        if role_intent:
            verify_body["role_intent"] = role_intent
        return await self.client.post("/api/v1/auth/otp/verify", json=verify_body)

    async def admin_action(self, fn: Any, user_id: uuid.UUID) -> None:
        actor = uuid.uuid4()
        now = self.clock.now()
        async with UnitOfWork(self.sessions) as uow:
            uow.session.raw.add(
                AdminUser(
                    id=actor,
                    email=f"{actor}@example.test",
                    full_name="Lifecycle Admin",
                    role="moderator",
                    password_hash="x" * 60,
                    totp_enabled=True,
                    review_identity_attested=True,
                    status="active",
                )
            )
            await uow.session.flush()
            await fn(uow.session, actor=actor, user_id=user_id, reason="lifecycle_gate", now=now)

    async def suspend(self, user_id: uuid.UUID) -> None:
        await self.admin_action(operations.suspend_user, user_id)

    async def restore(self, user_id: uuid.UUID) -> None:
        await self.admin_action(operations.restore_user, user_id)

    async def delete(self, user_id: uuid.UUID) -> None:
        await self.admin_action(operations.delete_user, user_id)

    async def session_restricted(self, session_id: uuid.UUID) -> bool:
        async with UnitOfWork(self.sessions) as uow:
            value = await uow.session.scalar(
                select(AuthSession.restricted).where(AuthSession.id == session_id)
            )
        return bool(value)

    async def current_probe(self, tokens: dict[str, str]) -> int:
        resp = await self.client.get("/api/v1/me/honour", headers=self.bearer(tokens))
        return resp.status_code

    async def restricted_probe(self, tokens: dict[str, str]) -> int:
        resp = await self.client.get("/api/v1/me/reports", headers=self.bearer(tokens))
        return resp.status_code


@pytest.fixture
async def lifecycle_env(
    test_database_url: str, test_redis_url: str, truncate_tables: None
) -> AsyncIterator[LifecycleEnv]:
    engine = create_async_engine(test_database_url, pool_size=5, max_overflow=0)
    sessions = create_sessionmaker(engine)
    clock = FrozenClock(SystemClock().now())
    settings = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        database_url=test_database_url,
        redis_url=test_redis_url,
        jwt_secrets=["j" * 40],
        identity_encryption_keys=[urlsafe_b64encode(bytes(range(32))).decode()],
        captcha_provider="turnstile",
        captcha_secret=SecretStr("c" * 40),
        access_ttl_seconds=120,
    )
    redis_client = create_redis(settings)
    sender = _Sender()
    app = create_app(settings, clock=clock)
    app.state.sessionmaker = sessions
    app.state.redis = redis_client
    app.state.settings_service = _SettingsService()
    app.state.rate_limiter = RateLimiter(SlidingWindowLimiter(redis_client), settings)
    app.state.captcha_verifier = _Captcha()
    app.state.otp_service = OtpService(
        redis_client,
        app.state.settings_service,
        sender,
        settings.otp_hmac_secret.get_secret_value(),
        f"mokama:test:lifecycle:{uuid.uuid4().hex}",
    )
    await run_seed(sessions)
    ip = unique_test_peer()
    transport = httpx.ASGITransport(app=app, client=(ip, 4321))
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://test") as client,
        ):
            yield LifecycleEnv(settings, clock, sessions, client, sender, ip, {})
    finally:
        await redis_client.aclose()
        await engine.dispose()


def _phone() -> str:
    return "+91" + str(6000000000 + uuid.uuid4().int % 3999999999)[:10]


async def _register(env: LifecycleEnv, role: str) -> tuple[str, uuid.UUID, dict[str, str]]:
    phone = _phone()
    resp = await env.login(phone, purpose="register", role_intent=role)
    assert resp.status_code == 200, resp.text
    tokens = resp.json()
    return phone, uuid.UUID(tokens["user_id"]), tokens


async def test_suspension_revokes_all_families_then_fresh_restricted_auth(
    lifecycle_env: LifecycleEnv,
) -> None:
    env = lifecycle_env
    phone, user_id, family_a = await _register(env, "worker")
    login_b = await env.login(phone)
    assert login_b.status_code == 200, login_b.text
    family_b = login_b.json()
    assert family_a["refresh_token"] != family_b["refresh_token"]
    assert await env.current_probe(family_a) == 200
    assert await env.current_probe(family_b) == 200

    # Suspend: every existing session (both families) is revoked.
    await env.suspend(user_id)
    assert await env.current_probe(family_a) == 401
    assert await env.current_probe(family_b) == 401
    refreshed = await env.client.post(
        "/api/v1/auth/refresh", json={"refresh_token": family_a["refresh_token"]}
    )
    assert refreshed.status_code == 401
    async with UnitOfWork(env.sessions) as uow:
        sessions = list(
            (await uow.session.execute(select(AuthSession).where(AuthSession.user_id == user_id)))
            .scalars()
            .all()
        )
    assert sessions and all(s.revoked_at is not None for s in sessions)

    # Fresh legitimate authentication succeeds — into a restricted session.
    fresh = await env.login(phone)
    assert fresh.status_code == 200, fresh.text
    restricted_tokens = fresh.json()
    assert restricted_tokens["status"] == "suspended"
    async with UnitOfWork(env.sessions) as uow:
        live = [
            s
            for s in (
                await uow.session.execute(select(AuthSession).where(AuthSession.user_id == user_id))
            )
            .scalars()
            .all()
            if s.revoked_at is None and s.rotated_at is None
        ]
    assert len(live) == 1 and live[0].restricted is True

    # Restricted reach: safety reporting works; Current surface refuses.
    assert await env.restricted_probe(restricted_tokens) == 200
    assert await env.current_probe(restricted_tokens) == 401
    subject = uuid.uuid4()
    async with UnitOfWork(env.sessions) as uow:
        uow.session.raw.add(
            User(id=subject, phone_e164=_phone(), phone_verified_at=env.clock.now())
        )
    report = await env.client.post(
        "/api/v1/reports",
        headers={**env.bearer(restricted_tokens), "Idempotency-Key": uuid.uuid4().hex},
        json={"subject_user_id": str(subject), "category": "fraud"},
    )
    assert report.status_code == 201, report.text
    block = await env.client.post(
        f"/api/v1/me/blocks/{subject}", headers=env.bearer(restricted_tokens), json={}
    )
    assert block.status_code == 401, block.text


async def test_restricted_refresh_rotation_survives_access_expiry(
    lifecycle_env: LifecycleEnv,
) -> None:
    env = lifecycle_env
    phone, user_id, _tokens = await _register(env, "worker")
    await env.suspend(user_id)
    fresh = await env.login(phone)
    assert fresh.status_code == 200
    restricted = fresh.json()

    # Access expiry kills the access token on both surfaces...
    env.clock.advance(seconds=121)
    assert await env.restricted_probe(restricted) == 401
    # ...but restricted refresh rotation works and stays restricted.
    rotated = await env.client.post(
        "/api/v1/auth/refresh", json={"refresh_token": restricted["refresh_token"]}
    )
    assert rotated.status_code == 200, rotated.text
    successor = rotated.json()
    assert await env.restricted_probe(successor) == 200
    assert await env.current_probe(successor) == 401
    # Replaying the rotated refresh token is refused (replay burns family).
    replay = await env.client.post(
        "/api/v1/auth/refresh", json={"refresh_token": restricted["refresh_token"]}
    )
    assert replay.status_code == 401


async def test_restore_never_upgrades_restricted_sessions_employer(
    lifecycle_env: LifecycleEnv,
) -> None:
    env = lifecycle_env
    phone, user_id, _tokens = await _register(env, "employer")
    await env.suspend(user_id)
    fresh = await env.login(phone)
    assert fresh.status_code == 200, fresh.text
    restricted = fresh.json()
    assert await env.restricted_probe(restricted) == 200

    await env.restore(user_id)
    # The pre-restore restricted token keeps working on the restricted
    # surface but gains nothing on Current.
    assert await env.current_probe(restricted) == 401
    assert await env.restricted_probe(restricted) == 200
    # Even rotating it after restore inherits the restriction.
    rotated = await env.client.post(
        "/api/v1/auth/refresh", json={"refresh_token": restricted["refresh_token"]}
    )
    assert rotated.status_code == 200, rotated.text
    assert await env.current_probe(rotated.json()) == 401
    assert await env.restricted_probe(rotated.json()) == 200
    # Only a fresh ordinary login regains full privileges.
    normal = await env.login(phone)
    assert normal.status_code == 200, normal.text
    normal_tokens = normal.json()
    assert await env.current_probe(normal_tokens) == 200
    assert await env.session_restricted(_sid(env, normal_tokens)) is False


def _sid(env: LifecycleEnv, tokens: dict[str, str]) -> uuid.UUID:
    from app.modules.auth.tokens import decode_access

    claims = decode_access(env.settings, tokens["access_token"], now=env.clock.now())
    return uuid.UUID(claims["sid"])


async def test_deleted_and_unverified_suspended_never_authenticate(
    lifecycle_env: LifecycleEnv,
) -> None:
    env = lifecycle_env
    # Deleted account: restricted access dies with the account; login refused.
    phone, user_id, _tokens = await _register(env, "worker")
    await env.suspend(user_id)
    fresh = await env.login(phone)
    assert fresh.status_code == 200
    restricted = fresh.json()
    assert await env.restricted_probe(restricted) == 200
    await env.delete(user_id)
    assert await env.restricted_probe(restricted) == 401
    assert (await env.login(phone)).status_code == 401

    # Suspended but phone-unverified: never authenticates (OD-8 guard).
    ghost_id = uuid.uuid4()
    ghost_phone = _phone()
    async with UnitOfWork(env.sessions) as uow:
        uow.session.raw.add(
            User(id=ghost_id, phone_e164=ghost_phone, status="suspended")  # unverified
        )
    assert (await env.login(ghost_phone)).status_code == 401


async def test_invalid_otp_and_attempt_exhaustion_refuse_suspended_login(
    lifecycle_env: LifecycleEnv,
) -> None:
    env = lifecycle_env
    phone, user_id, _tokens = await _register(env, "worker")
    await env.suspend(user_id)

    sent = await env.client.post(
        "/api/v1/auth/otp/send",
        json={"phone": phone, "purpose": "login", "captcha_token": "synthetic-captcha-token"},
    )
    assert sent.status_code == 202, sent.text
    challenge = sent.json()["challenge_id"]
    correct = env.sender.code
    assert correct is not None
    wrong = "000000" if correct != "000000" else "111111"
    for _ in range(5):
        refused = await env.client.post(
            "/api/v1/auth/otp/verify",
            json={"phone": phone, "purpose": "login", "challenge_id": challenge, "code": wrong},
        )
        assert refused.status_code == 401
    # Attempts exhausted: even the correct code is now refused.
    burned = await env.client.post(
        "/api/v1/auth/otp/verify",
        json={"phone": phone, "purpose": "login", "challenge_id": challenge, "code": correct},
    )
    assert burned.status_code == 401


# ---------------------------------------------------------------------------
# Prompt 18 item 2: suspended read-back is a strictly allowlisted projection
# of the ordinary inbox (positive catalogue mapping; unknown/future types
# stay invisible). Restricted sessions keep the projection even after the
# account is restored; only a fresh ordinary login sees the full inbox.
# ---------------------------------------------------------------------------

_ALLOWED_SEED = (
    "payment_released",
    "dispute_decided",
    "external_payment_update",
    "cancellation_compensation",
    "honour_appeal_decided",
)
_EXCLUDED_SEED = ("match_blast_new_job", "interest_received", "request_received")


async def _seed_notification(
    env: LifecycleEnv, user_id: uuid.UUID, notification_type: str, sequence: int
) -> uuid.UUID:
    from app.db.models.trust_ops import Notification

    row = Notification(
        user_id=user_id,
        notification_type=notification_type,
        title_code=f"notification.{notification_type}.title",
        body_code=f"notification.{notification_type}.body",
        params={},
        dedupe_key=f"suspended-projection:{user_id}:{sequence}",
        language="en",
        template_version=1,
        rendered_title="Seeded",
        rendered_body="Seeded notification",
        stream_seq=sequence,
    )
    row_id: uuid.UUID | None = None
    async with UnitOfWork(env.sessions) as uow:
        uow.session.raw.add(row)
        user = await uow.session.scalar(select(User).where(User.id == user_id))
        assert user is not None
        user.notification_stream_seq = max(user.notification_stream_seq or 0, sequence)
        await uow.session.flush()
        row_id = row.id  # only assigned at flush; capture inside the tx
    assert row_id is not None
    return row_id


async def _publish_outbox(env: LifecycleEnv) -> dict[str, int]:
    from app.workers.outbox_publisher import OutboxPublisher

    redis_client = create_redis(env.settings)
    try:
        publisher = OutboxPublisher(env.sessions, env.settings, env.clock, redis_client)
        return await publisher.run_once()
    finally:
        await redis_client.aclose()


async def _notification_read_at(env: LifecycleEnv, notification_id: uuid.UUID) -> Any:
    from app.db.models.trust_ops import Notification

    async with UnitOfWork(env.sessions) as uow:
        return await uow.session.scalar(
            select(Notification.read_at).where(Notification.id == notification_id)
        )


def test_suspended_readable_types_are_a_closed_positive_subset() -> None:
    from app.modules.notifications.catalogue import (
        ADMIN_ONLY_TYPES,
        ALL_TYPES,
        SUSPENDED_READABLE_TYPES,
    )

    # Every allowlisted type is a real catalogue type, and no admin-only
    # type can ever leak into a user inbox projection.
    assert SUSPENDED_READABLE_TYPES <= ALL_TYPES
    assert not (SUSPENDED_READABLE_TYPES & ADMIN_ONLY_TYPES)
    # Solicitation/discovery types are never allowlisted.
    for excluded in (*_EXCLUDED_SEED, "interest_batch_summary", "job_reopened"):
        assert excluded not in SUSPENDED_READABLE_TYPES


async def test_suspended_inbox_is_allowlist_projection_only(
    lifecycle_env: LifecycleEnv,
) -> None:
    env = lifecycle_env
    phone, user_id, ordinary_tokens = await _register(env, "worker")

    allowed_ids: dict[str, uuid.UUID] = {}
    sequence = 0
    for notification_type in _ALLOWED_SEED:
        sequence += 1
        allowed_ids[notification_type] = await _seed_notification(
            env, user_id, notification_type, sequence
        )
    excluded_ids: dict[str, uuid.UUID] = {}
    for notification_type in _EXCLUDED_SEED:
        sequence += 1
        excluded_ids[notification_type] = await _seed_notification(
            env, user_id, notification_type, sequence
        )

    # Suspend through the real admin path (revokes sessions, queues the
    # account_suspended outbox event), then materialize via the publisher.
    await env.suspend(user_id)
    published = await _publish_outbox(env)
    assert published["processed"] == 1 and published["failed"] == 0

    # The pre-suspension token is revoked: no inbox access at all.
    revoked = await env.client.get("/api/v1/me/notifications", headers=env.bearer(ordinary_tokens))
    assert revoked.status_code == 401, revoked.text

    # Fresh restricted authentication: only allowlisted notices are visible,
    # including the real suspension notice; unread counts disclose nothing
    # about the excluded backlog (5 seeded allowed + 1 suspension = 6).
    fresh = await env.login(phone)
    assert fresh.status_code == 200, fresh.text
    restricted_headers = env.bearer(fresh.json())

    listing = await env.client.get("/api/v1/me/notifications?limit=50", headers=restricted_headers)
    assert listing.status_code == 200, listing.text
    payload = listing.json()
    visible_types = {item["type"] for item in payload["items"]}
    assert visible_types == {*_ALLOWED_SEED, "account_suspended"}
    assert payload["unread_count"] == 6

    # Pagination walks only the projection (no excluded rows surface).
    paged_types: list[str] = []
    cursor: str | None = None
    for _ in range(10):
        page = await env.client.get(
            f"/api/v1/me/notifications?limit=2{'' if cursor is None else f'&cursor={cursor}'}",
            headers=restricted_headers,
        )
        assert page.status_code == 200, page.text
        body = page.json()
        paged_types.extend(item["type"] for item in body["items"])
        if not body["has_more"]:
            break
        cursor = body["next_cursor"]
        assert cursor
    else:  # pragma: no cover - loop bound guard
        raise AssertionError("pagination did not terminate")
    assert set(paged_types) == visible_types
    assert len(paged_types) == 6

    # Direct-ID access cannot bypass the filter: an excluded own notice is
    # indistinguishable from a missing one and stays unread.
    excluded_id = excluded_ids["match_blast_new_job"]
    bypass = await env.client.post(
        f"/api/v1/me/notifications/{excluded_id}/read", headers=restricted_headers
    )
    assert bypass.status_code == 404, bypass.text
    assert await _notification_read_at(env, excluded_id) is None

    # Cross-user access is denied the same way.
    _other_phone, other_id, _other_tokens = await _register(env, "worker")
    other_notice = await _seed_notification(env, other_id, "payment_released", 1)
    cross = await env.client.post(
        f"/api/v1/me/notifications/{other_notice}/read", headers=restricted_headers
    )
    assert cross.status_code == 404, cross.text
    assert await _notification_read_at(env, other_notice) is None

    # Mark-read works inside the projection.
    one_allowed = allowed_ids["payment_released"]
    marked = await env.client.post(
        f"/api/v1/me/notifications/{one_allowed}/read", headers=restricted_headers
    )
    assert marked.status_code == 200, marked.text
    assert await _notification_read_at(env, one_allowed) is not None

    # Mark-all touches only authorized notices: 5 unread allowed remain, the
    # 3 excluded stay unread, and the count afterwards is zero-disclosing.
    read_all = await env.client.post(
        "/api/v1/me/notifications/read-all", headers=restricted_headers
    )
    assert read_all.status_code == 200, read_all.text
    assert read_all.json()["updated"] == 5
    for excluded_notice_id in excluded_ids.values():
        assert await _notification_read_at(env, excluded_notice_id) is None
    after = await env.client.get("/api/v1/me/notifications", headers=restricted_headers)
    assert after.json()["unread_count"] == 0

    # Full-privilege surfaces stay closed to the restricted session.
    prefs = await env.client.get("/api/v1/me/notification-preferences", headers=restricted_headers)
    assert prefs.status_code == 401, prefs.text

    # Restoration does not upgrade the restricted session: still projection.
    await env.restore(user_id)
    still_restricted = await env.client.get(
        "/api/v1/me/notifications?limit=50", headers=restricted_headers
    )
    assert still_restricted.status_code == 200, still_restricted.text
    assert {item["type"] for item in still_restricted.json()["items"]} == visible_types

    # A fresh ordinary login regains the full inbox; the excluded notices
    # are still there and still unread (mark-all never touched them).
    full_login = await env.login(phone)
    assert full_login.status_code == 200, full_login.text
    full_headers = env.bearer(full_login.json())
    full_listing = await env.client.get("/api/v1/me/notifications?limit=50", headers=full_headers)
    assert full_listing.status_code == 200, full_listing.text
    full_types = {item["type"] for item in full_listing.json()["items"]}
    assert full_types == {*_ALLOWED_SEED, *_EXCLUDED_SEED, "account_suspended"}
    assert full_listing.json()["unread_count"] == 3
