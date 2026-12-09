from __future__ import annotations

import asyncio
import datetime as dt
import secrets
import threading
import uuid

import httpx
import pytest
from app.core.config import AppEnv, Settings
from app.core.db import create_sessionmaker
from app.core.ratelimit import RateLimiter
from app.core.redis import SlidingWindowLimiter, create_redis
from app.core.security import hash_password, verify_password
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession, User, UserRoleAssignment
from app.main import create_app
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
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
    test_database_url: str,
    test_redis_url: str,
    truncate_tables: None,
    monkeypatch: pytest.MonkeyPatch,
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
    other_phone = "+91" + str(6000000000 + uuid.uuid4().int % 3999999999)
    other_phone = other_phone[:13]
    user_id = uuid.uuid4()
    other_user_id = uuid.uuid4()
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
            uow.session.raw.add(
                User(
                    id=other_user_id,
                    phone_e164=other_phone,
                    phone_verified_at=dt.datetime.now(dt.UTC),
                    status="active",
                    pin_hash=hash_password("246810"),
                )
            )
            uow.session.raw.add(
                UserRoleAssignment(user_id=other_user_id, role="employer", role_status="incomplete")
            )
            await uow.session.flush()
        runtime_url = make_url(test_database_url).set(username="mokama_app", password=password)
        # SQLAlchemy URL.__str__ intentionally masks passwords as `***`. Using
        # that display form as a DSN authenticates with the literal mask. Render
        # explicitly only for the in-memory test engine/settings; never log it.
        runtime_database_url = runtime_url.render_as_string(hide_password=False)
        runtime_engine = create_async_engine(runtime_database_url, pool_size=5, max_overflow=0)
        async with runtime_engine.connect() as runtime_connection:
            runtime_identity = (
                await runtime_connection.execute(
                    text(
                        """SELECT current_user, r.rolsuper, r.rolcreatedb, r.rolcreaterole,
                                  n.nspowner = r.oid AS owns_public_schema,
                                  c.relowner = r.oid AS owns_auth_sessions
                           FROM pg_roles r
                           JOIN pg_namespace n ON n.nspname = 'public'
                           JOIN pg_class c ON c.relname = 'auth_sessions'
                           WHERE r.rolname = current_user"""
                    )
                )
            ).one()
            assert runtime_identity[0] == "mokama_app", "runtime-role-identity"
            assert runtime_identity[1:4] == (False, False, False), "runtime-role-privileges"
            assert not runtime_identity[4] and not runtime_identity[5], "runtime-role-ownership"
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
        # A unique IPv6 test peer avoids reusing the same fail-closed Redis IP
        # counter when chained integration and full gates execute minutes apart.
        import ipaddress

        test_peer = str(
            ipaddress.IPv6Address(
                0x20010DB8000000000000000000000000 | (uuid.uuid4().int & ((1 << 96) - 1))
            )
        )
        transport = httpx.ASGITransport(app=app, client=(test_peer, 2345))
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
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client_two:
                rotation_responses = await asyncio.gather(
                    client.post("/api/v1/auth/refresh", json={"refresh_token": first_refresh}),
                    client_two.post("/api/v1/auth/refresh", json={"refresh_token": first_refresh}),
                )
            assert sorted(response.status_code for response in rotation_responses) == [200, 401]
            successful_rotation = next(
                response for response in rotation_responses if response.status_code == 200
            )
            assert successful_rotation.headers["cache-control"] == "no-store"
            successor_response = next(
                response for response in rotation_responses if response.status_code == 200
            )
            successor = successor_response.json()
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

            fresh_a = await client.post(
                "/api/v1/auth/pin/login", json={"phone": phone, "pin": "864209"}
            )
            fresh_b = await client.post(
                "/api/v1/auth/pin/login", json={"phone": other_phone, "pin": "246810"}
            )
            second_b = await client.post(
                "/api/v1/auth/pin/login", json={"phone": other_phone, "pin": "246810"}
            )
            assert fresh_a.status_code == fresh_b.status_code == second_b.status_code == 200
            token_a = fresh_a.json()["access_token"]
            token_b = fresh_b.json()["access_token"]
            token_b2 = second_b.json()["access_token"]
            list_a = await client.get(
                "/api/v1/auth/sessions", headers={"Authorization": f"Bearer {token_a}"}
            )
            list_b = await client.get(
                "/api/v1/auth/sessions", headers={"Authorization": f"Bearer {token_b}"}
            )
            family_a = list_a.json()["sessions"][0]["id"]
            family_b = list_b.json()["sessions"][0]["id"]
            assert len(list_b.json()["sessions"]) == 2
            assert family_a not in {item["id"] for item in list_b.json()["sessions"]}
            cross_revoke_a = await client.delete(
                f"/api/v1/auth/sessions/{family_b}",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            cross_revoke_b = await client.delete(
                f"/api/v1/auth/sessions/{family_a}",
                headers={"Authorization": f"Bearer {token_b}"},
            )
            assert cross_revoke_a.status_code == cross_revoke_b.status_code == 401
            individual_revoke = await client.delete(
                f"/api/v1/auth/sessions/{family_a}",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert individual_revoke.status_code == 204
            assert (
                await client.get(
                    "/api/v1/auth/sessions", headers={"Authorization": f"Bearer {token_a}"}
                )
            ).status_code == 401
            fresh_a2 = await client.post(
                "/api/v1/auth/pin/login", json={"phone": phone, "pin": "864209"}
            )
            assert fresh_a2.status_code == 200
            token_a2 = fresh_a2.json()["access_token"]
            logout_a = await client.post(
                "/api/v1/auth/logout", headers={"Authorization": f"Bearer {token_a2}"}
            )
            assert logout_a.status_code == 204
            assert (
                await client.get(
                    "/api/v1/auth/sessions", headers={"Authorization": f"Bearer {token_a2}"}
                )
            ).status_code == 401
            logout_all_b = await client.post(
                "/api/v1/auth/logout-all", headers={"Authorization": f"Bearer {token_b}"}
            )
            assert logout_all_b.status_code == 204
            for access_token in (token_b, token_b2):
                response = await client.get(
                    "/api/v1/auth/sessions",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                assert response.status_code == 401
            suspended_login = await client.post(
                "/api/v1/auth/pin/login", json={"phone": other_phone, "pin": "246810"}
            )
            assert suspended_login.status_code == 200
            suspended_token = suspended_login.json()["access_token"]
            async with UnitOfWork(owner_sessions) as uow:
                suspended_user = (
                    await uow.session.execute(
                        select(User).where(User.id == other_user_id).with_for_update()
                    )
                ).scalar_one()
                suspended_user.status = "suspended"
            suspended_access = await client.get(
                "/api/v1/auth/sessions",
                headers={"Authorization": f"Bearer {suspended_token}"},
            )
            assert suspended_access.status_code == 401

            verification_started = threading.Event()
            release_verification = threading.Event()
            original_verify = verify_password

            def pause_verify(pin: str, encoded: str) -> bool:
                verification_started.set()
                release_verification.wait(timeout=10)
                return original_verify(pin, encoded)

            monkeypatch.setattr("app.modules.auth.service.verify_password", pause_verify)
            stale_login_task = asyncio.create_task(
                client.post("/api/v1/auth/pin/login", json={"phone": phone, "pin": "864209"})
            )
            assert await asyncio.to_thread(verification_started.wait, 10)
            try:
                async with UnitOfWork(owner_sessions) as uow:
                    changed_credential = (
                        await uow.session.execute(
                            select(User).where(User.id == user_id).with_for_update()
                        )
                    ).scalar_one()
                    changed_credential.pin_hash = hash_password("975310")
            finally:
                release_verification.set()
            stale_login = await stale_login_task
            assert stale_login.status_code == 401, "concurrent-pin-change-invalidates-stale-check"

            shared_phone = "+91" + str(7000000000 + uuid.uuid4().int % 2999999999)[:10]

            async def concurrently_claim_phone(account_id: uuid.UUID) -> str:
                try:
                    async with owner_engine.begin() as connection:
                        await connection.execute(
                            text("UPDATE users SET phone_e164=:phone WHERE id=:user_id"),
                            {"phone": shared_phone, "user_id": account_id},
                        )
                except IntegrityError:
                    return "conflict"
                return "committed"

            claims = await asyncio.gather(
                concurrently_claim_phone(user_id), concurrently_claim_phone(other_user_id)
            )
            assert sorted(claims) == ["committed", "conflict"]
        async with UnitOfWork(owner_sessions) as uow:
            rows = list(
                (
                    await uow.session.execute(
                        select(AuthSession).where(AuthSession.user_id == user_id)
                    )
                ).scalars()
            )
            assert len(rows) == 4
            assert all(row.revoked_at is not None for row in rows)
            assert all(row.auth_method == "pin" for row in rows)
            other_rows = list(
                (
                    await uow.session.execute(
                        select(AuthSession).where(AuthSession.user_id == other_user_id)
                    )
                ).scalars()
            )
            assert len(other_rows) == 3
            assert sum(row.revoked_at is not None for row in other_rows) == 2
            assert sum(row.revoked_at is None for row in other_rows) == 1
    finally:
        async with owner_engine.begin() as connection:
            await connection.execute(text("ALTER ROLE mokama_app PASSWORD NULL"))
        if runtime_engine is not None:
            await runtime_engine.dispose()
        await redis_client.aclose()
        await owner_engine.dispose()
