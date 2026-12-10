"""Prompt 08 HTTP surface: owner history, appeal submission and admin proof.

Drives the real ASGI app with real tokens over real PostgreSQL; the recent
password+TOTP contract is exercised through the same admin session machinery
production uses.
"""

from __future__ import annotations

import datetime as dt
import uuid
from base64 import urlsafe_b64encode
from typing import Any

import httpx
import pytest
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.db.models.identity import (
    AdminSession,
    AdminUser,
    AuthSession,
    User,
    UserRoleAssignment,
    WorkerProfile,
)
from app.main import create_app
from app.modules.admin_auth.credentials import HashSlots
from app.modules.admin_auth.service import AdminAuth
from app.modules.auth.tokens import issue_access
from app.modules.honour.events import label_for
from app.modules.reference.seed import run_seed
from app.modules.reference.settings_registry import REGISTRY

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 10, 9, 0, tzinfo=dt.UTC)


class StubSettings:
    def __init__(self, **overrides: Any) -> None:
        self.values: dict[str, Any] = {d.key: d.default for d in REGISTRY}
        self.values.update(overrides)

    async def get(self, key: str) -> Any:
        return self.values[key]


async def add_user_with_roles(sessions: Any, user_id: uuid.UUID, roles: tuple[str, ...]) -> None:
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            User(
                id=user_id,
                phone_e164=f"+918{(int.from_bytes(user_id.bytes[:4], 'big') % 10**9):09d}",
                phone_verified_at=NOW,
                language="en",
            )
        )
        await uow.session.flush()
        for role in roles:
            uow.session.raw.add(UserRoleAssignment(user_id=user_id, role=role))
            if role == "worker":
                uow.session.raw.add(
                    WorkerProfile(user_id=user_id, honour_score=50, honour_label=label_for(50))
                )


def user_headers(
    settings: Settings, user_id: uuid.UUID, session_id: uuid.UUID, clock: Any, roles: list[str]
) -> dict[str, str]:
    token = issue_access(
        settings, user_id=user_id, session_id=session_id, roles=roles, now=clock.now()
    )
    return {"Authorization": f"Bearer {token}"}


async def add_auth_session(
    sessions: Any, user_id: uuid.UUID, session_id: uuid.UUID, now: dt.datetime
) -> None:
    async with UnitOfWork(sessions) as uow:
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


def admin_headers(service: AdminAuth, pair: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {pair['access_token']}"}


@pytest.fixture
def app_settings(test_settings: Settings) -> Settings:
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


async def test_me_honour_history_requires_auth_and_hides_evidence(
    sessionmaker: Any, truncate_tables: None, app_settings: Settings, frozen_clock: Any
) -> None:
    from app.modules.honour import service as honour_service

    await run_seed(sessionmaker)
    user = uuid.uuid4()
    session_id = uuid.uuid4()
    await add_user_with_roles(sessionmaker, user, ("worker",))
    await add_auth_session(sessionmaker, user, session_id, frozen_clock.now())
    admin_id = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            AdminUser(
                id=admin_id,
                email=f"{admin_id}@example.test",
                full_name="Fixture Admin",
                role="moderator",
                password_hash="x" * 60,
                totp_enabled=True,
                review_identity_attested=True,
                status="active",
            )
        )
        await uow.session.flush()
        await honour_service.admin_adjust(
            uow.session,
            admin=honour_service.AdminActor(actor_id=admin_id, session_id=uuid.uuid4()),
            user_id=user,
            role="worker",
            delta=3,
            reason="api fixture adjustment",
            operation_ref="api_adjust01",
            now=NOW,
            settings=StubSettings(),
        )
    headers = user_headers(app_settings, user, session_id, frozen_clock, ["worker"])

    app = create_app(app_settings, clock=frozen_clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://mokama.test"
        ) as client,
    ):
        unauth = await client.get("/api/v1/me/honour")
        assert unauth.status_code == 401
        listing = await client.get("/api/v1/me/honour", headers=headers)
        assert listing.status_code == 200
        assert listing.headers["cache-control"] == "no-store"
        payload = listing.json()
        assert set(payload) == {"scores", "items", "next_cursor", "has_more"}
        assert set(payload["scores"]) == {"worker"}
        for item in payload["items"]:
            assert "evidence" not in item and "actor_id" not in item
            assert item["reason_code"].startswith("honour.event.")


async def test_me_honour_empty_history_for_fresh_profile(
    sessionmaker: Any, truncate_tables: None, app_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    user, session_id = uuid.uuid4(), uuid.uuid4()
    await add_user_with_roles(sessionmaker, user, ("worker", "employer"))
    await add_auth_session(sessionmaker, user, session_id, frozen_clock.now())
    headers = user_headers(app_settings, user, session_id, frozen_clock, ["worker", "employer"])
    app = create_app(app_settings, clock=frozen_clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://mokama.test"
        ) as client,
    ):
        listing = await client.get("/api/v1/me/honour", headers=headers)
        assert listing.status_code == 200
        payload = listing.json()
        assert payload["items"] == [] and payload["has_more"] is False
        assert payload["scores"]["worker"]["score"] == 50
        assert payload["scores"]["worker"]["label"] == "Average"


async def test_appeal_submission_http_lifecycle_and_idempotency(
    sessionmaker: Any, truncate_tables: None, app_settings: Settings, frozen_clock: Any
) -> None:
    from app.core.uow import UnitOfWork as UoW
    from app.modules.honour import service as honour_service

    await run_seed(sessionmaker)
    user, session_id = uuid.uuid4(), uuid.uuid4()
    await add_user_with_roles(sessionmaker, user, ("worker",))
    await add_auth_session(sessionmaker, user, session_id, frozen_clock.now())

    # Seed an appealable event (admin adjustment from a real admin row).
    admin_id = uuid.uuid4()
    async with UoW(sessionmaker) as uow:
        uow.session.raw.add(
            AdminUser(
                id=admin_id,
                email=f"{admin_id}@example.test",
                full_name="Fixture Admin",
                role="moderator",
                password_hash="x" * 60,
                totp_enabled=True,
                review_identity_attested=True,
                status="active",
            )
        )
        await uow.session.flush()
        applied = await honour_service.admin_adjust(
            uow.session,
            admin=honour_service.AdminActor(actor_id=admin_id, session_id=uuid.uuid4()),
            user_id=user,
            role="worker",
            delta=-4,
            reason="documented penalty under review",
            operation_ref="api_penal01",
            now=NOW,
            settings=StubSettings(),
        )

    headers = {
        **user_headers(app_settings, user, session_id, frozen_clock, ["worker"]),
        "Idempotency-Key": "appeal-submit-0001",
    }
    app = create_app(app_settings, clock=frozen_clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://mokama.test"
        ) as client,
    ):
        missing_key = await client.post(
            f"/api/v1/me/honour/events/{applied.id}/appeals",
            headers={k: v for k, v in headers.items() if k != "Idempotency-Key"},
            json={"statement": "no key"},
        )
        assert missing_key.status_code == 400

        created = await client.post(
            f"/api/v1/me/honour/events/{applied.id}/appeals",
            headers=headers,
            json={"statement": "The finding is not accurate"},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["state"] == "open"

        replay = await client.post(
            f"/api/v1/me/honour/events/{applied.id}/appeals",
            headers=headers,
            json={"statement": "The finding is not accurate"},
        )
        assert replay.status_code == created.status_code
        assert replay.json()["id"] == body["id"]

        second = await client.post(
            f"/api/v1/me/honour/events/{applied.id}/appeals",
            headers={**headers, "Idempotency-Key": "appeal-submit-0002"},
            json={"statement": "one lifecycle only"},
        )
        assert second.status_code == 409

        stranger_session = uuid.uuid4()
        stranger = uuid.uuid4()
        await add_user_with_roles(sessionmaker, stranger, ("worker",))
        await add_auth_session(sessionmaker, stranger, stranger_session, frozen_clock.now())
        stranger_headers = {
            **user_headers(app_settings, stranger, stranger_session, frozen_clock, ["worker"]),
            "Idempotency-Key": "appeal-submit-0003",
        }
        foreign = await client.post(
            f"/api/v1/me/honour/events/{applied.id}/appeals",
            headers=stranger_headers,
            json={"statement": "not my event"},
        )
        assert foreign.status_code == 404


async def test_admin_adjust_and_decide_over_http(
    sessionmaker: Any, truncate_tables: None, app_settings: Settings, frozen_clock: Any
) -> None:
    from app.modules.honour import service as honour_service

    await run_seed(sessionmaker)
    user = uuid.uuid4()
    await add_user_with_roles(sessionmaker, user, ("worker",))
    service = AdminAuth(sessionmaker, app_settings, frozen_clock, HashSlots())

    moderator_id, support_id = uuid.uuid4(), uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        for actor, role in ((moderator_id, "moderator"), (support_id, "support")):
            uow.session.raw.add(
                AdminUser(
                    id=actor,
                    email=f"{actor}@example.test",
                    full_name="API Admin",
                    role=role,
                    password_hash="x" * 60,
                    totp_enabled=True,
                    review_identity_attested=True,
                    status="active",
                )
            )
        await uow.session.flush()
        applied = await honour_service.admin_adjust(
            uow.session,
            admin=honour_service.AdminActor(actor_id=moderator_id, session_id=uuid.uuid4()),
            user_id=user,
            role="worker",
            delta=-4,
            reason="penalty under review via api",
            operation_ref="api_penal02",
            now=NOW,
            settings=StubSettings(),
        )

    async def session_headers(actor: uuid.UUID, *, recent: bool) -> dict[str, str]:
        async with UnitOfWork(sessionmaker) as uow:
            admin = await uow.session.raw.get(AdminUser, actor)
            assert admin is not None
            pair = await service._issue(uow.session, admin, frozen_clock.now())
            await uow.session.flush()
            record = await uow.session.raw.get(
                AdminSession, service.parse(str(pair["access_token"])).session
            )
            assert record is not None
            if recent:
                record.recent_totp_at = frozen_clock.now()
        return {"Authorization": f"Bearer {pair['access_token']}"}

    stale = await session_headers(moderator_id, recent=False)
    fresh = await session_headers(moderator_id, recent=True)
    support = await session_headers(support_id, recent=True)

    app = create_app(app_settings, clock=frozen_clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://mokama.test"
        ) as client,
    ):
        body = {
            "user_id": str(user),
            "role": "worker",
            "delta": 2,
            "reason": "documented correction",
            "operation_ref": "api_adjust02",
        }
        stale_proof = await client.post(
            "/api/v1/admin/honour/adjust",
            headers={**stale, "Idempotency-Key": "adjust-0001"},
            json=body,
        )
        assert stale_proof.status_code == 403
        assert stale_proof.json()["error"]["details"]["reason"] == "recent_totp_required"

        denied = await client.post(
            "/api/v1/admin/honour/adjust",
            headers={**support, "Idempotency-Key": "adjust-0002"},
            json=body,
        )
        assert denied.status_code == 403

        adjusted = await client.post(
            "/api/v1/admin/honour/adjust",
            headers={**fresh, "Idempotency-Key": "adjust-0003"},
            json=body,
        )
        assert adjusted.status_code == 201, adjusted.text
        assert adjusted.json()["effective_delta"] == 2

        # Appeal decision needs no recent proof but needs REVIEW and independence.
        user_session = uuid.uuid4()
        await add_auth_session(sessionmaker, user, user_session, frozen_clock.now())
        user_auth = user_headers(app_settings, user, user_session, frozen_clock, ["worker"])
        submitted = await client.post(
            f"/api/v1/me/honour/events/{applied.id}/appeals",
            headers={**user_auth, "Idempotency-Key": "appeal-0001"},
            json={"statement": "review please"},
        )
        assert submitted.status_code == 201, submitted.text
        appeal_id = submitted.json()["id"]

        support_decide = await client.post(
            f"/api/v1/admin/honour/appeals/{appeal_id}/decide",
            headers={**support, "Idempotency-Key": "decide-0001"},
            json={"decision": "approve", "reason": "support may not review"},
        )
        assert support_decide.status_code == 403

        decided = await client.post(
            f"/api/v1/admin/honour/appeals/{appeal_id}/decide",
            headers={**fresh, "Idempotency-Key": "decide-0002"},
            json={"decision": "approve", "reason": "penalty evidence overturned"},
        )
        assert decided.status_code == 200, decided.text
        correction = decided.json()["correction"]
        assert correction is not None and correction["requested_delta"] == 4

        listing = await client.get("/api/v1/admin/honour/appeals", headers=fresh)
        assert listing.status_code == 200
        assert any(item["id"] == appeal_id for item in listing.json()["items"])
        detail = await client.get(f"/api/v1/admin/honour/appeals/{appeal_id}", headers=fresh)
        assert detail.status_code == 200
        assert detail.json()["state"] == "approved"
