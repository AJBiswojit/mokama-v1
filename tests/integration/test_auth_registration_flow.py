from __future__ import annotations

import uuid

import httpx
import pytest
from app.core.config import AppEnv, Settings
from app.core.db import create_sessionmaker
from app.core.ratelimit import RateLimiter
from app.core.redis import SlidingWindowLimiter, create_redis
from app.core.security import verify_password
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession, User, UserRoleAssignment
from app.main import create_app
from app.modules.auth.otp import DeliveryReceipt, OtpService
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration


class _SettingsService:
    async def get_fresh(self, key: str) -> int:
        return {
            "OTP_TTL_SECONDS": 300,
            "OTP_MAX_ATTEMPTS": 5,
            "OTP_RESEND_COOLDOWN_SECONDS": 45,
            "OTP_SENDS_PER_HOUR_PER_PHONE": 5,
            "OTP_SENDS_PER_HOUR_PER_IP": 20,
            "OTP_SENDS_PER_DAY_PER_DEVICE": 200,
            "PIN_LENGTH": 6,
        }[key]


class _TestSender:
    def __init__(self) -> None:
        self.code: str | None = None

    async def send(self, *, phone_e164: str, code: str, purpose: str) -> DeliveryReceipt:
        self.code = code
        return DeliveryReceipt(accepted=True, message_id="fixture-accepted")


async def test_otp_registration_creates_one_incomplete_role_and_session(
    test_database_url: str, test_redis_url: str, truncate_tables: None
) -> None:
    engine = create_async_engine(test_database_url, pool_size=5, max_overflow=0)
    sessions = create_sessionmaker(engine)
    settings_service = _SettingsService()
    sender = _TestSender()
    settings = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        database_url=test_database_url,
        redis_url=test_redis_url,
        jwt_secrets=["j" * 40],
    )
    redis_client = create_redis(settings)
    app = create_app(settings)
    app.state.sessionmaker = sessions
    app.state.redis = redis_client
    app.state.settings_service = settings_service
    app.state.rate_limiter = RateLimiter(SlidingWindowLimiter(redis_client), settings)
    namespace = f"mokama:test:registration:{uuid.uuid4().hex}"
    app.state.otp_service = OtpService(
        redis_client,
        settings_service,
        sender,
        settings.otp_hmac_secret.get_secret_value(),
        namespace,
    )
    phone = "+91" + str(6000000000 + uuid.uuid4().int % 3999999999)
    phone = phone[:13]
    transport = httpx.ASGITransport(
        app=app, client=(f"198.51.100.{uuid.uuid4().int % 240 + 1}", 4321)
    )
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            sent = await client.post(
                "/api/v1/auth/otp/send",
                json={
                    "phone": phone,
                    "purpose": "register",
                    "role_intent": "worker",
                    "device_label": "fixture-device",
                },
            )
            assert sent.status_code == 202, sent.text
            assert sent.headers["cache-control"] == "no-store"
            challenge = sent.json()["challenge_id"]
            assert sender.code is not None and sender.code not in sent.text
            verified = await client.post(
                "/api/v1/auth/otp/verify",
                json={
                    "phone": phone,
                    "purpose": "register",
                    "challenge_id": challenge,
                    "code": sender.code,
                    "role_intent": "worker",
                },
            )
            assert verified.status_code == 200, verified.text
            assert verified.headers["cache-control"] == "no-store"
            result = verified.json()
            assert result["status"] == "phone_verified"
            assert result["roles"] == [{"role": "worker", "status": "incomplete"}]
            assert result["access_token"] and result["refresh_token"]
            set_pin = await client.post(
                "/api/v1/auth/pin/set",
                json={"pin": "864209"},
                headers={"Authorization": f"Bearer {result['access_token']}"},
            )
            assert set_pin.status_code == 204
            old_access = await client.get(
                "/api/v1/auth/sessions",
                headers={"Authorization": f"Bearer {result['access_token']}"},
            )
            assert old_access.status_code == 401
            replay = await client.post(
                "/api/v1/auth/otp/verify",
                json={
                    "phone": phone,
                    "purpose": "register",
                    "challenge_id": challenge,
                    "code": sender.code,
                    "role_intent": "worker",
                },
            )
            assert replay.status_code == 401
        async with UnitOfWork(sessions) as uow:
            user = (
                await uow.session.execute(select(User).where(User.phone_e164 == phone))
            ).scalar_one()
            roles = list(
                (
                    await uow.session.execute(
                        select(UserRoleAssignment).where(UserRoleAssignment.user_id == user.id)
                    )
                ).scalars()
            )
            auth_sessions = list(
                (
                    await uow.session.execute(
                        select(AuthSession).where(AuthSession.user_id == user.id)
                    )
                ).scalars()
            )
            assert len(roles) == 1 and roles[0].role_status == "incomplete"
            assert len(auth_sessions) == 1 and auth_sessions[0].auth_method == "otp"
            assert auth_sessions[0].revoked_at is not None
            assert user.pin_hash is not None and verify_password("864209", user.pin_hash)
    finally:
        keys = [key async for key in redis_client.scan_iter(f"{namespace}:*")]
        if keys:
            await redis_client.delete(*keys)
        await redis_client.aclose()
        await engine.dispose()
