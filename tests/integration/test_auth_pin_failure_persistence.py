from __future__ import annotations

import asyncio
import datetime as dt
import uuid

import httpx
import pytest
from app.core.config import AppEnv, Settings
from app.core.db import create_sessionmaker
from app.core.ratelimit import RateLimiter
from app.core.redis import SlidingWindowLimiter, create_redis
from app.core.security import hash_password
from app.core.uow import UnitOfWork
from app.db.models.identity import User
from app.main import create_app
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from tests.support import unique_test_peer

pytestmark = pytest.mark.integration


class _SettingsService:
    async def get_fresh(self, key: str) -> int:
        return {
            "PIN_LENGTH": 6,
            "OTP_MAX_ATTEMPTS": 5,
            "PIN_MAX_FAILURES": 5,
            "PIN_LOCKOUT_SECONDS": 900,
        }[key]


async def test_failed_pin_lockout_is_committed_before_http_error(
    test_database_url: str, test_redis_url: str, truncate_tables: None
) -> None:
    engine = create_async_engine(test_database_url, pool_size=5, max_overflow=0)
    sessions = create_sessionmaker(engine)
    redis_client = create_redis(
        Settings(
            _env_file=None,
            app_env=AppEnv.TEST,
            database_url=test_database_url,
            redis_url=test_redis_url,
        )
    )
    phone = "+91" + str(6000000000 + uuid.uuid4().int % 3999999999)
    phone = phone[:13]
    stored_hash = hash_password("864209")
    async with UnitOfWork(sessions) as uow:
        user = User(
            phone_e164=phone,
            phone_verified_at=dt.datetime.now(dt.UTC),
            status="active",
            pin_hash=stored_hash,
        )
        uow.session.raw.add(user)
        await uow.session.flush()
        user_id = user.id

    settings = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        database_url=test_database_url,
        redis_url=test_redis_url,
        jwt_secrets=["t" * 40],
    )
    app = create_app(settings)
    app.state.sessionmaker = sessions
    app.state.redis = redis_client
    app.state.settings_service = _SettingsService()
    app.state.rate_limiter = RateLimiter(SlidingWindowLimiter(redis_client), settings)
    client_address = unique_test_peer()
    transport = httpx.ASGITransport(app=app, client=(client_address, 1234))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            statuses = []
            for _ in range(5):
                result = await client.post(
                    "/api/v1/auth/pin/login", json={"phone": phone, "pin": "000000"}
                )
                statuses.append(result.status_code)
            assert statuses == [401] * 5
        async with UnitOfWork(sessions) as uow:
            persisted = (
                await uow.session.execute(select(User).where(User.id == user_id))
            ).scalar_one()
            assert persisted.pin_failed_count == 0
            assert persisted.pin_locked_until is not None
            assert persisted.pin_recovery_required is True
            persisted.pin_failed_count = 0
            persisted.pin_locked_until = None
            persisted.pin_recovery_required = False
        concurrent_transport = httpx.ASGITransport(app=app, client=(client_address, 2345))
        async with (
            httpx.AsyncClient(transport=concurrent_transport, base_url="http://test") as client_a,
            httpx.AsyncClient(transport=concurrent_transport, base_url="http://test") as client_b,
        ):
            responses = await asyncio.gather(
                client_a.post("/api/v1/auth/pin/login", json={"phone": phone, "pin": "000000"}),
                client_b.post("/api/v1/auth/pin/login", json={"phone": phone, "pin": "000000"}),
                client_a.post("/api/v1/auth/pin/login", json={"phone": phone, "pin": "000000"}),
                client_b.post("/api/v1/auth/pin/login", json={"phone": phone, "pin": "000000"}),
                client_a.post("/api/v1/auth/pin/login", json={"phone": phone, "pin": "000000"}),
            )
            assert [response.status_code for response in responses] == [401] * 5
        async with UnitOfWork(sessions) as uow:
            persisted = (
                await uow.session.execute(select(User).where(User.id == user_id))
            ).scalar_one()
            assert persisted.pin_recovery_required is True
            assert persisted.pin_locked_until is not None
    finally:
        await redis_client.aclose()
        await engine.dispose()
