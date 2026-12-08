from __future__ import annotations

import datetime as dt
import secrets
import uuid

import httpx
import pytest
from app.core.config import AppEnv, Settings
from app.core.db import create_sessionmaker
from app.core.ratelimit import RateLimiter
from app.core.redis import SlidingWindowLimiter, create_redis
from app.core.security import hash_password
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession, User, UserRoleAssignment
from app.main import create_app
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration


class _SettingsService:
    async def get_fresh(self, key: str) -> int:
        return {
            "PIN_LENGTH": 6,
            "PIN_MAX_FAILURES": 5,
            "PIN_LOCKOUT_SECONDS": 900,
            "OTP_MAX_ATTEMPTS": 5,
        }[key]


async def test_restricted_runtime_auth_and_refresh_replay_revoke_family(
    test_database_url: str, test_redis_url: str, truncate_tables: None
) -> None:
    owner_engine = create_async_engine(test_database_url, pool_size=5, max_overflow=0)
    owner_sessions = create_sessionmaker(owner_engine)
    redis_settings = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        database_url=test_database_url,
        redis_url=test_redis_url,
    )
    redis_client = create_redis(redis_settings)
    password = secrets.token_urlsafe(24)
    phone = "+91" + str(6000000000 + uuid.uuid4().int % 3999999999)
    phone = phone[:13]
    user_id = uuid.uuid4()
    runtime_engine = None
    try:
        async with owner_engine.begin() as connection:
            command = await connection.scalar(
                text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
                {"password": password},
            )
            await connection.execute(text(command))
        async with UnitOfWork(owner_sessions) as uow:
            user = User(
                id=user_id,
                phone_e164=phone,
                phone_verified_at=dt.datetime.now(dt.UTC),
                status="active",
                pin_hash=hash_password("864209"),
            )
            uow.session.raw.add(user)
            uow.session.raw.add(
                UserRoleAssignment(user_id=user_id, role="worker", role_status="incomplete")
            )
            await uow.session.flush()
        runtime_url = make_url(test_database_url).set(username="mokama_app", password=password)
        # SQLAlchemy URL.__str__ intentionally masks passwords as `***`. Using
        # that display form as a DSN authenticates with the literal mask. Render
        # explicitly only for the in-memory test engine/settings; never log it.
        runtime_database_url = runtime_url.render_as_string(hide_password=False)
        runtime_engine = create_async_engine(runtime_database_url, pool_size=5, max_overflow=0)
        runtime_sessions = create_sessionmaker(runtime_engine)
        settings = Settings(
            _env_file=None,
            app_env=AppEnv.TEST,
            database_url=runtime_database_url,
            redis_url=test_redis_url,
            jwt_secrets=["r" * 40],
        )
        app = create_app(settings)
        app.state.sessionmaker = runtime_sessions
        app.state.redis = redis_client
        app.state.settings_service = _SettingsService()
        app.state.rate_limiter = RateLimiter(SlidingWindowLimiter(redis_client), settings)
        transport = httpx.ASGITransport(
            app=app, client=(f"203.0.113.{uuid.uuid4().int % 240 + 1}", 2345)
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            login = await client.post(
                "/api/v1/auth/pin/login", json={"phone": phone, "pin": "864209"}
            )
            assert login.status_code == 200, login.text
            assert login.headers["cache-control"] == "no-store"
            pair = login.json()
            assert pair["roles"] == [{"role": "worker", "status": "incomplete"}]
            first_refresh = pair["refresh_token"]
            first_access = pair["access_token"]
            session_response = await client.get(
                "/api/v1/auth/sessions", headers={"Authorization": f"Bearer {first_access}"}
            )
            assert session_response.status_code == 200
            rotated = await client.post(
                "/api/v1/auth/refresh", json={"refresh_token": first_refresh}
            )
            assert rotated.status_code == 200, rotated.text
            successor = rotated.json()
            assert successor["refresh_token"] != first_refresh
            replay = await client.post(
                "/api/v1/auth/refresh", json={"refresh_token": first_refresh}
            )
            assert replay.status_code == 401
            revoked_access = await client.get(
                "/api/v1/auth/sessions",
                headers={"Authorization": f"Bearer {successor['access_token']}"},
            )
            assert revoked_access.status_code == 401
        async with UnitOfWork(owner_sessions) as uow:
            rows = list(
                (
                    await uow.session.execute(
                        select(AuthSession).where(AuthSession.user_id == user_id)
                    )
                ).scalars()
            )
            assert len(rows) == 2
            assert all(row.revoked_at is not None for row in rows)
            assert all(row.auth_method == "pin" for row in rows)
    finally:
        async with owner_engine.begin() as connection:
            await connection.execute(text("ALTER ROLE mokama_app PASSWORD NULL"))
        if runtime_engine is not None:
            await runtime_engine.dispose()
        await redis_client.aclose()
        await owner_engine.dispose()
