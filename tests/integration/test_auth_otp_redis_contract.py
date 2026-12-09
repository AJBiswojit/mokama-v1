from __future__ import annotations

import asyncio
import uuid

import pytest
import redis.asyncio as redis_asyncio
from app.core.errors import RateLimited, ServiceUnavailable
from app.modules.auth.otp import DeliveryReceipt, OtpSender, OtpService

pytestmark = pytest.mark.integration


class _Settings:
    def __init__(self, *, cooldown: int = 0, ttl: int = 300, phone_cap: int = 20) -> None:
        self.values = {
            "OTP_TTL_SECONDS": ttl,
            "OTP_MAX_ATTEMPTS": 5,
            "OTP_RESEND_COOLDOWN_SECONDS": cooldown,
            "OTP_SENDS_PER_HOUR_PER_PHONE": phone_cap,
            "OTP_SENDS_PER_HOUR_PER_IP": 100,
            "OTP_SENDS_PER_DAY_PER_DEVICE": 200,
        }

    async def get_fresh(self, key: str) -> int:
        return self.values[key]


class _Sender:
    def __init__(self) -> None:
        self.codes: list[str] = []
        self.started: asyncio.Event | None = None
        self.release: asyncio.Event | None = None

    async def send(self, *, phone_e164: str, code: str, purpose: str) -> DeliveryReceipt:
        self.codes.append(code)
        if self.started and len(self.codes) == 1:
            self.started.set()
            assert self.release is not None
            await self.release.wait()
        return DeliveryReceipt(accepted=True, message_id="test-provider-accepted")


class _FailedSender:
    async def send(self, *, phone_e164: str, code: str, purpose: str) -> DeliveryReceipt:
        return DeliveryReceipt(accepted=False)


class _TimeoutSender:
    async def send(self, *, phone_e164: str, code: str, purpose: str) -> DeliveryReceipt:
        raise TimeoutError("synthetic provider timeout")


async def _service(
    test_redis_url: str, sender: OtpSender, *, settings: _Settings | None = None
) -> tuple[OtpService, redis_asyncio.Redis, str]:
    client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    namespace = f"mokama:test:auth:{uuid.uuid4().hex}"
    return (
        OtpService(client, settings or _Settings(), sender, "test-only-secret" * 3, namespace),
        client,
        namespace,
    )


async def _cleanup(client: redis_asyncio.Redis, namespace: str) -> None:
    keys = [key async for key in client.scan_iter(f"{namespace}:*")]
    if keys:
        await client.delete(*keys)
    await client.aclose()


async def test_atomic_otp_verification_is_single_use(test_redis_url: str) -> None:
    sender = _Sender()
    service, client, namespace = await _service(test_redis_url, sender)
    independent_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    independent_service = OtpService(
        independent_client, service.settings, sender, service.secret, namespace
    )
    try:
        challenge = await service.issue(
            phone="9876543210", purpose="login", ip="192.0.2.1", device="fixture-device"
        )
        results = await asyncio.gather(
            *[
                (service if index % 2 == 0 else independent_service).verify(
                    phone="+919876543210",
                    purpose="login",
                    challenge=challenge,
                    code=sender.codes[0],
                    max_attempts=5,
                )
                for index in range(12)
            ]
        )
        assert sum(results) == 1
        key_names = [key async for key in client.scan_iter(f"{namespace}:*")]
        assert all("9876543210" not in key for key in key_names)
    finally:
        await independent_client.aclose()
        await _cleanup(client, namespace)


async def test_attempt_cap_burns_challenge(test_redis_url: str) -> None:
    sender = _Sender()
    service, client, namespace = await _service(test_redis_url, sender)
    try:
        challenge = await service.issue(
            phone="9876543220", purpose="login", ip="192.0.2.20", device="attempt-test"
        )
        for _ in range(5):
            assert not await service.verify(
                phone="9876543220",
                purpose="login",
                challenge=challenge,
                code="000000",
                max_attempts=5,
            )
        assert not await service.verify(
            phone="9876543220",
            purpose="login",
            challenge=challenge,
            code=sender.codes[0],
            max_attempts=5,
        )
    finally:
        await _cleanup(client, namespace)


async def test_resend_cooldown_and_phone_cap_survive_replacement(test_redis_url: str) -> None:
    sender = _Sender()
    service, client, namespace = await _service(
        test_redis_url, sender, settings=_Settings(cooldown=0, phone_cap=2)
    )
    try:
        first = await service.issue(
            phone="9876543221", purpose="register", ip="192.0.2.21", device="resend-test"
        )
        second = await service.issue(
            phone="9876543221", purpose="register", ip="192.0.2.21", device="resend-test"
        )
        assert first != second
        assert not await service.verify(
            phone="9876543221",
            purpose="register",
            challenge=first,
            code=sender.codes[0],
            max_attempts=5,
        )
        assert await service.verify(
            phone="9876543221",
            purpose="register",
            challenge=second,
            code=sender.codes[1],
            max_attempts=5,
        )
        with pytest.raises(RateLimited):
            await service.issue(
                phone="9876543221", purpose="register", ip="192.0.2.21", device="resend-test"
            )
    finally:
        await _cleanup(client, namespace)


async def test_otp_purpose_mismatch_is_rejected(test_redis_url: str) -> None:
    sender = _Sender()
    service, client, namespace = await _service(test_redis_url, sender)
    try:
        challenge = await service.issue(
            phone="9876543223", purpose="login", ip="192.0.2.23", device="purpose-test"
        )
        assert not await service.verify(
            phone="9876543223",
            purpose="pin_reset",
            challenge=challenge,
            code=sender.codes[0],
            max_attempts=5,
        )
        assert await service.verify(
            phone="9876543223",
            purpose="login",
            challenge=challenge,
            code=sender.codes[0],
            max_attempts=5,
        )
    finally:
        await _cleanup(client, namespace)


async def test_redis_outage_fails_closed() -> None:
    sender = _Sender()
    unavailable = redis_asyncio.Redis.from_url(
        "redis://127.0.0.1:1/1", decode_responses=True, socket_connect_timeout=0.1
    )
    service = OtpService(unavailable, _Settings(), sender, "test-only-secret" * 3)
    try:
        with pytest.raises(ServiceUnavailable):
            await service.issue(
                phone="9876543224", purpose="login", ip="192.0.2.24", device="outage-test"
            )
        assert sender.codes == []
    finally:
        await unavailable.aclose()


async def test_expired_challenge_cannot_be_verified(test_redis_url: str) -> None:
    sender = _Sender()
    service, client, namespace = await _service(test_redis_url, sender, settings=_Settings(ttl=1))
    try:
        challenge = await service.issue(
            phone="9876543222", purpose="register", ip="192.0.2.22", device="expiry-test"
        )
        await asyncio.sleep(1.1)
        assert not await service.verify(
            phone="9876543222",
            purpose="register",
            challenge=challenge,
            code=sender.codes[0],
            max_attempts=5,
        )
    finally:
        await _cleanup(client, namespace)


async def test_failed_delivery_never_leaves_usable_otp(test_redis_url: str) -> None:
    service, client, namespace = await _service(test_redis_url, _FailedSender())
    try:
        with pytest.raises(ServiceUnavailable):
            await service.issue(
                phone="9876543211", purpose="register", ip="192.0.2.2", device="fixture-device"
            )
        assert not [key async for key in client.scan_iter(f"{namespace}:challenge:*")]
    finally:
        await _cleanup(client, namespace)


async def test_provider_timeout_cannot_leave_usable_challenge(test_redis_url: str) -> None:
    service, client, namespace = await _service(test_redis_url, _TimeoutSender())
    try:
        with pytest.raises(ServiceUnavailable):
            await service.issue(
                phone="9876543213", purpose="register", ip="192.0.2.4", device="timeout-test"
            )
        assert not [key async for key in client.scan_iter(f"{namespace}:challenge:*")]
        assert not [key async for key in client.scan_iter(f"{namespace}:current:*")]
    finally:
        await _cleanup(client, namespace)


async def test_stale_provider_response_cannot_activate_replaced_challenge(
    test_redis_url: str,
) -> None:
    sender = _Sender()
    sender.started = asyncio.Event()
    sender.release = asyncio.Event()
    service, client, namespace = await _service(test_redis_url, sender)
    try:
        first = asyncio.create_task(
            service.issue(
                phone="9876543212", purpose="register", ip="192.0.2.3", device="fixture-device"
            )
        )
        await sender.started.wait()
        second = await service.issue(
            phone="9876543212", purpose="register", ip="192.0.2.3", device="fixture-device"
        )
        sender.release.set()
        with pytest.raises(ServiceUnavailable):
            await first
        assert await service.verify(
            phone="9876543212",
            purpose="register",
            challenge=second,
            code=sender.codes[1],
            max_attempts=5,
        )
    finally:
        sender.release.set()
        await _cleanup(client, namespace)
