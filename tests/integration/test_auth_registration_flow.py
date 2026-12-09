from __future__ import annotations

import datetime as dt
import json
import uuid
from base64 import urlsafe_b64encode

import httpx
import pytest
from app.core.config import AppEnv, Settings
from app.core.db import create_sessionmaker
from app.core.identity_crypto import IdentityCipher
from app.core.ratelimit import RateLimiter
from app.core.redis import SlidingWindowLimiter, create_redis
from app.core.security import hash_password, verify_password
from app.core.uow import UnitOfWork
from app.db.models.idempotency import IdempotencyKey
from app.db.models.identity import (
    AuthSession,
    Consent,
    EmployerProfile,
    OTPEvent,
    PhoneChangeRequest,
    User,
    UserRoleAssignment,
    WorkerProfile,
)
from app.main import create_app
from app.modules.auth.otp import DeliveryReceipt, OtpService
from app.modules.auth.recovery import recovery_old_identity
from pydantic import SecretStr
from sqlalchemy import select, text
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
            "PIN_MAX_FAILURES": 5,
            "PIN_LOCKOUT_SECONDS": 900,
        }[key]


class _TestCaptcha:
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls: list[tuple[str, str]] = []

    async def verify(self, token: str, remote_ip: str) -> bool:
        self.calls.append((token, remote_ip))
        return self.result


class _TestSender:
    def __init__(self) -> None:
        self.code: str | None = None
        self.codes: list[str] = []
        self.fail_next_with_timeout = False
        self.provider_secret = "synthetic-provider-secret-never-log"

    async def send(self, *, phone_e164: str, code: str, purpose: str) -> DeliveryReceipt:
        self.code = code
        self.codes.append(code)
        if self.fail_next_with_timeout:
            self.fail_next_with_timeout = False
            raise TimeoutError(f"synthetic provider credential={self.provider_secret} code={code}")
        return DeliveryReceipt(accepted=True, message_id="fixture-accepted")

    def latest_code(self) -> str | None:
        return self.code


async def test_otp_registration_creates_one_incomplete_role_and_session(
    test_database_url: str,
    test_redis_url: str,
    truncate_tables: None,
    caplog: pytest.LogCaptureFixture,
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
        identity_encryption_keys=[urlsafe_b64encode(bytes(range(32))).decode()],
        captcha_provider="turnstile",
        captcha_secret=SecretStr("c" * 40),
    )
    redis_client = create_redis(settings)
    app = create_app(settings)
    app.state.sessionmaker = sessions
    captcha = _TestCaptcha()
    app.state.captcha_verifier = captcha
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
    failed_phone = "+91" + str(6000000000 + uuid.uuid4().int % 3999999999)[:10]
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            validation_phone = "sensitive-invalid-phone-value"
            validation_provider_credential = "synthetic-validation-provider-credential"
            validation_error = await client.post(
                "/api/v1/auth/otp/send",
                json={
                    "phone": validation_phone,
                    "purpose": "register",
                    "captcha_token": validation_provider_credential,
                },
            )
            assert validation_error.status_code == 422
            assert validation_phone not in validation_error.text
            assert validation_provider_credential not in validation_error.text
            captcha_body = {
                "phone": failed_phone,
                "purpose": "register",
                "role_intent": "worker",
                "captcha_token": "synthetic-captcha-token",
            }
            captcha_transport = httpx.ASGITransport(
                app=app, client=(f"192.0.2.{uuid.uuid4().int % 240 + 1}", 4567)
            )
            async with httpx.AsyncClient(
                transport=captcha_transport, base_url="http://test"
            ) as captcha_client:
                app.state.captcha_verifier = None
                unavailable_captcha = await captcha_client.post(
                    "/api/v1/auth/otp/send", json=captcha_body
                )
                assert unavailable_captcha.status_code == 503, "captcha-missing-fails-closed"
                rejected_captcha = _TestCaptcha(result=False)
                app.state.captcha_verifier = rejected_captcha
                rejected = await captcha_client.post("/api/v1/auth/otp/send", json=captcha_body)
                assert rejected.status_code == 403 and sender.code is None, (
                    "captcha-rejection-blocks-otp"
                )
            app.state.captcha_verifier = captcha
            provider_failure_phone = "+91" + str(6000000000 + uuid.uuid4().int % 3999999999)[:10]
            sender.fail_next_with_timeout = True
            provider_failure_transport = httpx.ASGITransport(
                app=app, client=(f"203.0.113.{uuid.uuid4().int % 240 + 1}", 4987)
            )
            async with httpx.AsyncClient(
                transport=provider_failure_transport, base_url="http://test"
            ) as provider_failure_client:
                provider_failure = await provider_failure_client.post(
                    "/api/v1/auth/otp/send",
                    json={
                        "phone": provider_failure_phone,
                        "purpose": "register",
                        "captcha_token": "synthetic-captcha-token",
                    },
                )
            failed_provider_code = sender.latest_code()
            assert provider_failure.status_code == 503
            assert provider_failure_phone not in provider_failure.text
            assert sender.provider_secret not in provider_failure.text
            assert failed_provider_code is not None
            assert failed_provider_code not in provider_failure.text
            failed_send = await client.post(
                "/api/v1/auth/otp/send",
                json={
                    "phone": failed_phone,
                    "purpose": "register",
                    "role_intent": "worker",
                    "captcha_token": "synthetic-captcha-token",
                },
            )
            assert failed_send.status_code == 202
            consumed_code = sender.latest_code()
            assert consumed_code is not None
            async with engine.begin() as connection:
                await connection.execute(
                    text("""CREATE OR REPLACE FUNCTION public.auth_test_reject_user_insert()
                           RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                             RAISE EXCEPTION 'synthetic test failure' USING ERRCODE='23514';
                           END $$""")
                )
                await connection.execute(
                    text("""CREATE TRIGGER auth_test_reject_user_insert
                           BEFORE INSERT ON users FOR EACH ROW
                           EXECUTE FUNCTION public.auth_test_reject_user_insert()""")
                )
            try:
                failure_transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
                async with httpx.AsyncClient(
                    transport=failure_transport, base_url="http://test"
                ) as failure_client:
                    failed_verify = await failure_client.post(
                        "/api/v1/auth/otp/verify",
                        json={
                            "phone": failed_phone,
                            "purpose": "register",
                            "challenge_id": failed_send.json()["challenge_id"],
                            "code": consumed_code,
                            "role_intent": "worker",
                        },
                    )
                assert failed_verify.status_code == 500, "otp-consumed-db-failure-http"
                assert "INTERNAL_ERROR" in failed_verify.text
                assert "unexpected error occurred" in failed_verify.text.lower()
                assert failed_phone not in failed_verify.text
                assert consumed_code not in failed_verify.text
            finally:
                async with engine.begin() as connection:
                    await connection.execute(
                        text("DROP TRIGGER IF EXISTS auth_test_reject_user_insert ON users")
                    )
                    await connection.execute(
                        text("DROP FUNCTION IF EXISTS public.auth_test_reject_user_insert()")
                    )
            retry = await client.post(
                "/api/v1/auth/otp/verify",
                json={
                    "phone": failed_phone,
                    "purpose": "register",
                    "challenge_id": failed_send.json()["challenge_id"],
                    "code": consumed_code,
                    "role_intent": "worker",
                },
            )
            assert retry.status_code == 401, "consumed-otp-not-restored"
            async with UnitOfWork(sessions) as uow:
                assert (
                    await uow.session.execute(
                        select(User.id).where(User.phone_e164 == failed_phone)
                    )
                ).scalar_one_or_none() is None
            sent = await client.post(
                "/api/v1/auth/otp/send",
                json={
                    "phone": phone,
                    "purpose": "register",
                    "role_intent": "worker",
                    "device_label": "fixture-device",
                    "captcha_token": "synthetic-captcha-token",
                },
            )
            assert sent.status_code == 202, sent.text
            assert sent.headers["cache-control"] == "no-store"
            assert captcha.calls and captcha.calls[0][0] == "synthetic-captcha-token"
            challenge = sent.json()["challenge_id"]
            registration_code = sender.latest_code()
            assert registration_code is not None and registration_code not in sent.text
            verified = await client.post(
                "/api/v1/auth/otp/verify",
                json={
                    "phone": phone,
                    "purpose": "register",
                    "challenge_id": challenge,
                    "code": registration_code,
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
            async with UnitOfWork(sessions) as uow:
                user_row = (
                    await uow.session.execute(select(User).where(User.phone_e164 == phone))
                ).scalar_one()
                user_row.pin_recovery_required = True
                user_row.pin_locked_until = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=15)
            forced_pin_login = await client.post(
                "/api/v1/auth/pin/login", json={"phone": phone, "pin": "864209"}
            )
            assert forced_pin_login.status_code == 401, "locked-pin-requires-otp-reset"
            wrong_purpose_reset = await client.post(
                "/api/v1/auth/pin/reset",
                json={
                    "phone": phone,
                    "challenge_id": challenge,
                    "code": "000000",
                    "pin": "111222",
                },
            )
            assert wrong_purpose_reset.status_code == 401, "login-otp-not-pin-reset-proof"
            reset_otp = await client.post(
                "/api/v1/auth/otp/send",
                json={
                    "phone": phone,
                    "purpose": "pin_reset",
                    "captcha_token": "synthetic-captcha-token",
                },
            )
            assert reset_otp.status_code == 202
            reset_code = sender.latest_code()
            assert reset_code is not None
            reset_digest_values = []
            for key in [key async for key in redis_client.scan_iter(f"{namespace}:challenge:*")]:
                payload = await redis_client.get(key)
                if payload:
                    item = json.loads(payload)
                    if item.get("state") == "active":
                        reset_digest_values.append(item["digest"])
            assert len(reset_digest_values) == 1
            reset_pin = await client.post(
                "/api/v1/auth/pin/reset",
                json={
                    "phone": phone,
                    "challenge_id": reset_otp.json()["challenge_id"],
                    "code": reset_code,
                    "pin": "111222",
                },
            )
            assert reset_pin.status_code == 204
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
                    "code": registration_code,
                    "role_intent": "worker",
                },
            )
            assert replay.status_code == 401
            employer_otp = await client.post(
                "/api/v1/auth/otp/send",
                json={
                    "phone": phone,
                    "purpose": "login",
                    "role_intent": "employer",
                    "captcha_token": "synthetic-captcha-token",
                },
            )
            assert employer_otp.status_code == 202
            employer_code = sender.latest_code()
            assert employer_code is not None
            employer_login = await client.post(
                "/api/v1/auth/otp/verify",
                json={
                    "phone": phone,
                    "purpose": "login",
                    "challenge_id": employer_otp.json()["challenge_id"],
                    "code": employer_code,
                    "role_intent": "employer",
                },
            )
            assert employer_login.status_code == 200
            assert {(role["role"], role["status"]) for role in employer_login.json()["roles"]} == {
                ("worker", "incomplete"),
                ("employer", "incomplete"),
            }
            intruder_phone = "+91" + str(7000000000 + uuid.uuid4().int % 2999999999)[:10]
            async with UnitOfWork(sessions) as uow:
                intruder = User(
                    phone_e164=intruder_phone,
                    phone_verified_at=dt.datetime.now(dt.UTC),
                    status="active",
                    pin_hash=hash_password("357913"),
                )
                uow.session.raw.add(intruder)
                await uow.session.flush()
                uow.session.raw.add(
                    UserRoleAssignment(user_id=intruder.id, role="worker", role_status="incomplete")
                )
            intruder_transport = httpx.ASGITransport(
                app=app, client=(f"192.0.2.{uuid.uuid4().int % 240 + 1}", 7654)
            )
            async with httpx.AsyncClient(
                transport=intruder_transport, base_url="http://test"
            ) as intruder_client:
                intruder_login = await intruder_client.post(
                    "/api/v1/auth/pin/login",
                    json={"phone": intruder_phone, "pin": "357913"},
                )
            assert intruder_login.status_code == 200
            new_phone = "+91" + str(7000000000 + uuid.uuid4().int % 2999999999)[:10]
            change_start = await client.post(
                "/api/v1/auth/phone-change/start",
                json={"phone": new_phone},
                headers={"Authorization": f"Bearer {employer_login.json()['access_token']}"},
            )
            assert change_start.status_code == 202
            unverified_new_proof = await client.post(
                "/api/v1/auth/phone-change/confirm-new",
                json={
                    "request_id": change_start.json()["request_id"],
                    "phone": new_phone,
                    "challenge_id": change_start.json()["challenge_id"],
                    "code": sender.latest_code(),
                },
                headers={"Authorization": f"Bearer {employer_login.json()['access_token']}"},
            )
            assert unverified_new_proof.status_code == 401
            old_code = sender.latest_code()
            assert old_code is not None
            old_proof = await client.post(
                "/api/v1/auth/phone-change/confirm-old",
                json={
                    "request_id": change_start.json()["request_id"],
                    "phone": new_phone,
                    "challenge_id": change_start.json()["challenge_id"],
                    "code": old_code,
                },
                headers={"Authorization": f"Bearer {employer_login.json()['access_token']}"},
            )
            assert old_proof.status_code == 200
            new_code = sender.latest_code()
            assert new_code is not None
            changed_target = "+91" + str(8000000000 + uuid.uuid4().int % 1999999999)[:10]
            cross_user_proof = await client.post(
                "/api/v1/auth/phone-change/confirm-new",
                json={
                    "request_id": old_proof.json()["request_id"],
                    "phone": new_phone,
                    "challenge_id": old_proof.json()["challenge_id"],
                    "code": new_code,
                },
                headers={"Authorization": f"Bearer {intruder_login.json()['access_token']}"},
            )
            wrong_target_proof = await client.post(
                "/api/v1/auth/phone-change/confirm-new",
                json={
                    "request_id": old_proof.json()["request_id"],
                    "phone": changed_target,
                    "challenge_id": old_proof.json()["challenge_id"],
                    "code": new_code,
                },
                headers={"Authorization": f"Bearer {employer_login.json()['access_token']}"},
            )
            wrong_request_proof = await client.post(
                "/api/v1/auth/phone-change/confirm-new",
                json={
                    "request_id": str(uuid.uuid4()),
                    "phone": new_phone,
                    "challenge_id": old_proof.json()["challenge_id"],
                    "code": new_code,
                },
                headers={"Authorization": f"Bearer {employer_login.json()['access_token']}"},
            )
            assert (
                cross_user_proof.status_code
                == wrong_target_proof.status_code
                == wrong_request_proof.status_code
                == 401
            )
            new_proof = await client.post(
                "/api/v1/auth/phone-change/confirm-new",
                json={
                    "request_id": old_proof.json()["request_id"],
                    "phone": new_phone,
                    "challenge_id": old_proof.json()["challenge_id"],
                    "code": new_code,
                },
                headers={"Authorization": f"Bearer {employer_login.json()['access_token']}"},
            )
            assert new_proof.status_code == 204
            revoked_after_phone_change = await client.get(
                "/api/v1/auth/sessions",
                headers={"Authorization": f"Bearer {employer_login.json()['access_token']}"},
            )
            assert revoked_after_phone_change.status_code == 401
            recovery_phone = "+91" + str(6000000000 + uuid.uuid4().int % 3999999999)[:10]
            recovery_start = await client.post(
                "/api/v1/auth/phone-recovery/start",
                json={
                    "account_phone": new_phone,
                    "new_phone": recovery_phone,
                    "evidence": "synthetic support evidence reference",
                    "captcha_token": "synthetic-captcha-token",
                },
            )
            assert recovery_start.status_code == 202
            recovery_code = sender.latest_code()
            assert recovery_code is not None
            recovery_confirm = await client.post(
                "/api/v1/auth/phone-recovery/confirm",
                json={
                    "request_id": recovery_start.json()["request_id"],
                    "new_phone": recovery_phone,
                    "challenge_id": recovery_start.json()["challenge_id"],
                    "code": recovery_code,
                },
            )
            assert recovery_confirm.status_code == 202
            replay_recovery = await client.post(
                "/api/v1/auth/phone-recovery/confirm",
                json={
                    "request_id": recovery_start.json()["request_id"],
                    "new_phone": recovery_phone,
                    "challenge_id": recovery_start.json()["challenge_id"],
                    "code": recovery_code,
                },
            )
            assert replay_recovery.status_code == 401
            async with UnitOfWork(sessions) as uow:
                pending_recovery = (
                    await uow.session.execute(
                        select(PhoneChangeRequest).where(
                            PhoneChangeRequest.id == uuid.UUID(recovery_start.json()["request_id"])
                        )
                    )
                ).scalar_one()
                pending_recovery.not_before = dt.datetime.now(dt.UTC) - dt.timedelta(days=1)
        async with UnitOfWork(sessions) as uow:
            user = (
                await uow.session.execute(select(User).where(User.phone_e164 == new_phone))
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
            otp_events = list((await uow.session.execute(select(OTPEvent))).scalars())
            auth_replays = list(
                (
                    await uow.session.execute(
                        select(IdempotencyKey).where(IdempotencyKey.route.like("%/api/v1/auth/%"))
                    )
                ).scalars()
            )
            assert auth_replays == []
            assert all(len(row.token_hash) == 64 for row in auth_sessions)
            plaintext_credentials = {
                result["access_token"],
                result["refresh_token"],
                employer_login.json()["access_token"],
                employer_login.json()["refresh_token"],
            }
            assert all(row.token_hash not in plaintext_credentials for row in auth_sessions)
            assert all(len(event.phone_hash) == 64 for event in otp_events)
            assert all(
                event.phone_hash not in {phone, failed_phone, new_phone, recovery_phone}
                for event in otp_events
            )
            assert {role.role for role in roles} == {"worker", "employer"}
            assert all(role.role_status == "incomplete" for role in roles)
            profile = (
                await uow.session.execute(
                    select(WorkerProfile).where(WorkerProfile.user_id == user.id)
                )
            ).scalar_one()
            employer_profile = (
                await uow.session.execute(
                    select(EmployerProfile).where(EmployerProfile.user_id == user.id)
                )
            ).scalar_one()
            assert profile.full_name is None and profile.state_id is None
            assert employer_profile.employer_type is None and employer_profile.pincode is None
            consent_rows = list(
                (
                    await uow.session.execute(select(Consent).where(Consent.user_id == user.id))
                ).scalars()
            )
            assert {row.consent_type for row in consent_rows} == {"terms", "privacy_notice"}
            assert {row.role for row in consent_rows} == {"worker", "employer"}
            assert all(not row.granted for row in consent_rows)
            assert all(row.version == "pending" and row.granted_at is None for row in consent_rows)
            assert len(auth_sessions) == 2
            assert all(row.auth_method == "otp" for row in auth_sessions)
            assert sum(row.revoked_at is not None for row in auth_sessions) == 2
            recovery_request = (
                await uow.session.execute(
                    select(PhoneChangeRequest).where(
                        PhoneChangeRequest.id == uuid.UUID(recovery_start.json()["request_id"])
                    )
                )
            ).scalar_one()
            assert recovery_request.state == "under_review"
            assert recovery_request.new_phone_verified_at is not None
            assert recovery_request.not_before is not None
            assert recovery_request.notice_sent_at is None
            assert recovery_request.completed_at is None
            assert recovery_request.recovery_path == "lost_phone"
            assert recovery_request.old_identity_hash == recovery_old_identity(
                settings.otp_hmac_secret.get_secret_value(), user
            )
            cipher = IdentityCipher(settings.identity_encryption_keys)
            assert (
                recovery_request.encrypted_target
                and recovery_phone not in recovery_request.encrypted_target
            )
            assert (
                cipher.decrypt(
                    recovery_request.encrypted_target, f"recovery-target:{recovery_request.id}"
                )
                == recovery_phone
            )
            assert recovery_request.encrypted_explanation
            assert (
                cipher.decrypt(
                    recovery_request.encrypted_explanation,
                    f"recovery-explanation:{recovery_request.id}",
                )
                == "synthetic support evidence reference"
            )
            assert user.phone_e164 == new_phone
            assert user.pin_hash is not None and verify_password("111222", user.pin_hash)
            assert user.pin_recovery_required is False and user.pin_locked_until is None
            log_text = (
                caplog.text
                + "\n"
                + "\n".join(
                    record.getMessage() + repr(record.__dict__) for record in caplog.records
                )
            )
            assert settings.captcha_secret is not None
            sensitive_values = [
                *sender.codes,
                *reset_digest_values,
                "864209",
                "111222",
                user.pin_hash,
                *(session.token_hash for session in auth_sessions),
                sender.provider_secret,
                validation_phone,
                validation_provider_credential,
                provider_failure_phone,
                failed_provider_code,
                intruder_phone,
                settings.jwt_secrets[0],
                settings.otp_hmac_secret.get_secret_value(),
                settings.captcha_secret.get_secret_value(),
                phone,
                failed_phone,
                new_phone,
                recovery_phone,
                result["access_token"],
                result["refresh_token"],
                employer_login.json()["access_token"],
                employer_login.json()["refresh_token"],
            ]
            assert all(value not in log_text for value in sensitive_values)
    finally:
        keys = [key async for key in redis_client.scan_iter(f"{namespace}:*")]
        if keys:
            await redis_client.delete(*keys)
        await redis_client.aclose()
        await engine.dispose()
