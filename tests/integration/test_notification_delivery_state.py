"""Provider invocation, retry, uncertainty and quota boundary regressions."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
import redis.asyncio as redis_asyncio
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.security import hmac_sha256
from app.core.uow import UnitOfWork
from app.db.models.identity import User
from app.db.models.trust_ops import Notification, NotificationDelivery, NotificationPreference
from app.modules.notifications.delivery import DeliveryClaim, DeliveryWorker
from app.modules.notifications.providers.base import ProviderFailureError, SubmissionResult
from app.modules.notifications.quota import NotificationQuota, QuotaConfigurationError
from sqlalchemy import select

pytestmark = pytest.mark.integration


class Caps:
    def __init__(self, *, user: int = 1000, global_: int = 10000, spend: int = 100000) -> None:
        self.values = {
            "USER_DAILY_CAP": user,
            "GLOBAL_DAILY_CAP": global_,
            "DAILY_SPEND_CAP_PAISE": spend,
            "QUIET_HOURS": "21:00-07:00",
        }

    async def get_fresh(self, key: str) -> Any:
        for suffix, value in self.values.items():
            if key.endswith(suffix):
                return value
        raise AssertionError(key)


class RetryingAdapter:
    provider_name = "test-sms"
    test_only = True
    timeout_seconds = 2

    def __init__(self, failure: ProviderFailureError | None = None) -> None:
        self.failure = failure
        self.calls = 0
        self.operation_keys: list[str] = []

    async def estimate_cost_paise(self, *, channel: str, body: str) -> int:
        assert channel == "sms" and body
        return 25

    async def submit(
        self,
        *,
        channel: str,
        recipient: str,
        title: str,
        body: str,
        operation_key: str,
    ) -> SubmissionResult:
        assert channel == "sms" and recipient.startswith("+91")
        assert title and body
        self.calls += 1
        self.operation_keys.append(operation_key)
        if self.failure is not None:
            raise self.failure
        return SubmissionResult(
            accepted=True,
            provider_name=self.provider_name,
            provider_message_id=f"message-{self.calls}",
        )


async def _queued_sms(
    sessionmaker: Any,
    settings: Settings,
    user_id: uuid.UUID,
    *,
    notification_type: str = "account_approved",
) -> tuple[uuid.UUID, uuid.UUID, str]:
    phone = f"+916{user_id.int % 10**9:09d}"
    notification_id = uuid.uuid4()
    operation = f"notification:{notification_id}:sms"
    binding = hmac_sha256(
        settings.otp_hmac_secret.get_secret_value(), f"notification-recipient:sms:{phone}"
    )
    async with UnitOfWork(sessionmaker) as uow:
        user = User(
            id=user_id,
            phone_e164=phone,
            phone_verified_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
            language="en",
        )
        uow.session.raw.add(user)
        uow.session.raw.add(
            Notification(
                id=notification_id,
                user_id=user_id,
                notification_type=notification_type,
                title_code=f"notification.{notification_type}.title",
                body_code=f"notification.{notification_type}.body",
                params={},
                dedupe_key=f"delivery-state:{uuid.uuid4()}",
                language="en",
                template_version=1,
                rendered_title="Account update",
                rendered_body="Your account has an update.",
                stream_seq=1,
            )
        )
        uow.session.raw.add(
            NotificationPreference(
                user_id=user_id,
                channel="sms",
                event_class=notification_type,
                enabled=True,
            )
        )
        uow.session.raw.add(
            NotificationDelivery(
                notification_id=notification_id,
                channel="sms",
                status="queued",
                operation_key=operation,
                recipient_binding_hash=binding,
            )
        )
    return user_id, notification_id, operation


async def _delivery(sessionmaker: Any, notification_id: uuid.UUID) -> NotificationDelivery:
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.scalar(
            select(NotificationDelivery).where(
                NotificationDelivery.notification_id == notification_id,
                NotificationDelivery.channel == "sms",
            )
        )
        assert row is not None
        return row
    raise AssertionError("unreachable")


async def test_retry_budget_attempt_identity_backoff_jitter_and_exhaustion(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    _user_id, notification_id, operation = await _queued_sms(
        sessionmaker, test_settings, uuid.uuid4()
    )
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    adapter = RetryingAdapter(ProviderFailureError("provider_busy", retryable=True))
    worker = DeliveryWorker(
        sessionmaker,
        test_settings,
        frozen_clock,
        redis_client,
        Caps(),
        adapters={"sms": adapter},
    )
    try:
        for attempt in range(1, test_settings.notification_delivery_max_attempts + 1):
            result = await worker.run_once()
            assert result["claimed"] == 1
            row = await _delivery(sessionmaker, notification_id)
            assert row.attempts == attempt
            assert adapter.calls == attempt
            assert set(adapter.operation_keys) == {operation}
            if attempt < test_settings.notification_delivery_max_attempts:
                assert row.status == "queued" and row.outcome == "retryable_failure"
                assert row.next_attempt_at is not None
                actual_delay = (row.next_attempt_at - frozen_clock.now()).total_seconds()
                base = min(
                    test_settings.notification_retry_initial_seconds
                    * test_settings.notification_retry_multiplier ** (attempt - 1),
                    test_settings.notification_retry_max_seconds,
                )
                assert (
                    base * 0.8
                    <= actual_delay
                    <= min(base * 1.2, test_settings.notification_retry_max_seconds)
                )
            else:
                assert row.status == "failed" and row.outcome == "exhausted"
                assert row.next_attempt_at is None
            frozen_clock.advance(days=1)
        assert adapter.calls == test_settings.notification_delivery_max_attempts == 5
    finally:
        await redis_client.aclose()


async def test_retry_delay_respects_configured_exponential_jitter_and_cap(
    test_settings: Settings,
    sessionmaker: Any,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    worker = DeliveryWorker(
        sessionmaker,
        test_settings,
        frozen_clock,
        redis_client,
        Caps(),
        adapters={},
    )
    try:
        for attempt in range(1, 12):
            delay = worker._retry_delay("same-operation-key", attempt)
            maximum = min(
                test_settings.notification_retry_initial_seconds
                * test_settings.notification_retry_multiplier ** (attempt - 1),
                test_settings.notification_retry_max_seconds,
            )
            assert maximum * 0.8 <= delay <= test_settings.notification_retry_max_seconds
            assert delay <= maximum * 1.2
    finally:
        await redis_client.aclose()


async def test_ambiguous_provider_failure_is_not_resubmitted_by_normal_polling(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    _, notification_id, operation = await _queued_sms(sessionmaker, test_settings, uuid.uuid4())
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    adapter = RetryingAdapter(
        ProviderFailureError("connection_lost_after_send", retryable=False, uncertain=True)
    )
    worker = DeliveryWorker(
        sessionmaker,
        test_settings,
        frozen_clock,
        redis_client,
        Caps(),
        adapters={"sms": adapter},
    )
    try:
        first = await worker.run_once()
        assert first["claimed"] == 1 and first["blocked"] == 1
        row = await _delivery(sessionmaker, notification_id)
        assert row.status == "failed" and row.outcome == "uncertain"
        assert row.attempts == 1 and row.operation_key == operation
        second = await worker.run_once()
        assert second["claimed"] == 0 and adapter.calls == 1
        stale_claim = DeliveryClaim(row.id, uuid.uuid4(), 9)
        assert await worker._process(stale_claim) == "blocked"
        assert adapter.calls == 1
    finally:
        await redis_client.aclose()


async def test_expired_inflight_provider_response_cannot_overwrite_newer_uncertain_state(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    _, notification_id, _ = await _queued_sms(sessionmaker, test_settings, uuid.uuid4())
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowAdapter(RetryingAdapter):
        timeout_seconds = 600

        async def submit(self, **kwargs: Any) -> SubmissionResult:
            self.calls += 1
            self.operation_keys.append(kwargs["operation_key"])
            entered.set()
            await release.wait()
            return SubmissionResult(
                accepted=True,
                provider_name=self.provider_name,
                provider_message_id="late-acceptance",
            )

    adapter = SlowAdapter()
    worker_a = DeliveryWorker(
        sessionmaker, test_settings, frozen_clock, redis_client, Caps(), adapters={"sms": adapter}
    )
    worker_b = DeliveryWorker(
        sessionmaker, test_settings, frozen_clock, redis_client, Caps(), adapters={"sms": adapter}
    )
    task = asyncio.create_task(worker_a.run_once())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        frozen_clock.advance(seconds=test_settings.notification_claim_lease_seconds + 631)
        second = await worker_b.run_once()
        assert second["claimed"] == 0
        row = await _delivery(sessionmaker, notification_id)
        assert row.status == "failed" and row.outcome == "uncertain"
        release.set()
        await task
        final = await _delivery(sessionmaker, notification_id)
        assert final.status == "failed" and final.outcome == "uncertain"
        assert final.provider_message_id is None
        assert adapter.calls == 1
    finally:
        release.set()
        await redis_client.aclose()


async def test_crash_after_reservation_before_provider_call_is_fenced_uncertain(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.uow import assert_no_active_transaction

    _, notification_id, _ = await _queued_sms(sessionmaker, test_settings, uuid.uuid4())
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    adapter = RetryingAdapter()
    worker = DeliveryWorker(
        sessionmaker,
        test_settings,
        frozen_clock,
        redis_client,
        Caps(),
        adapters={"sms": adapter},
    )
    original = assert_no_active_transaction

    def fail_before_wire_call(operation: str) -> None:
        if operation == "notification provider submission":
            raise OSError("simulated crash before network call")
        original(operation)

    monkeypatch.setattr(
        "app.modules.notifications.delivery.assert_no_active_transaction",
        fail_before_wire_call,
    )
    try:
        outcome = await worker.run_once()
        row = await _delivery(sessionmaker, notification_id)
        assert outcome["blocked"] == 1
        assert adapter.calls == 0
        assert row.attempts == 1 and row.outcome == "uncertain"
        frozen_clock.advance(seconds=test_settings.notification_claim_lease_seconds + 1)
        await worker.run_once()
        assert adapter.calls == 0
        final = await _delivery(sessionmaker, notification_id)
        assert final.status == "failed" and final.outcome == "uncertain"
    finally:
        await redis_client.aclose()


async def test_provider_acceptance_then_postgres_persistence_failure_does_not_resend(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, notification_id, operation = await _queued_sms(sessionmaker, test_settings, uuid.uuid4())
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    adapter = RetryingAdapter()
    worker = DeliveryWorker(
        sessionmaker,
        test_settings,
        frozen_clock,
        redis_client,
        Caps(),
        adapters={"sms": adapter},
    )

    async def fail_accepted_persistence(*args: Any, **kwargs: Any) -> None:
        raise OSError("simulated PostgreSQL persistence error after provider acceptance")

    monkeypatch.setattr(worker, "_persist_accepted", fail_accepted_persistence)
    try:
        with pytest.raises(OSError, match="persistence error"):
            await worker.run_once()
        assert adapter.calls == 1 and adapter.operation_keys == [operation]
        reserved = await _delivery(sessionmaker, notification_id)
        assert reserved.status == "queued" and reserved.outcome == "uncertain"
        assert reserved.attempts == 1 and reserved.lease_token is not None
        frozen_clock.advance(seconds=test_settings.notification_claim_lease_seconds + 1)
        await worker.run_once()
        final = await _delivery(sessionmaker, notification_id)
        assert final.status == "failed" and final.outcome == "uncertain"
        assert adapter.calls == 1
    finally:
        await redis_client.aclose()


async def test_retryable_configuration_requires_fail_closed_quota_settings(
    test_redis_url: str,
) -> None:
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)

    class MissingCaps:
        async def get_fresh(self, key: str) -> Any:
            return None

    try:
        quota = NotificationQuota(redis_client, MissingCaps())
        with pytest.raises(QuotaConfigurationError):
            await quota.reserve(
                user_id=f"missing-cap-{uuid.uuid4()}",
                channel="sms",
                estimated_cost_paise=10,
            )
    finally:
        await redis_client.aclose()


async def test_concurrent_quota_reservations_enforce_message_and_spend_caps(
    test_redis_url: str,
) -> None:
    from app.core.redis import rate_limit_key

    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    user_id = f"concurrent-quota-{uuid.uuid4()}"
    scopes = ("user", "global", "spend")
    keys = [
        rate_limit_key(
            "mokama", f"notification:whatsapp:{scope}", user_id if scope == "user" else "whatsapp"
        )
        for scope in scopes
    ]

    class Limited:
        def __init__(self, *, user: int, global_: int, spend: int) -> None:
            self.user = user
            self.global_ = global_
            self.spend = spend

        async def get_fresh(self, key: str) -> Any:
            if key.endswith("USER_DAILY_CAP"):
                return self.user
            if key.endswith("GLOBAL_DAILY_CAP"):
                return self.global_
            if key.endswith("DAILY_SPEND_CAP_PAISE"):
                return self.spend
            raise AssertionError(key)

    try:
        # Clear only the exact synthetic test keys; never flush the Redis database.
        await redis_client.delete(*keys)
        message_quota = NotificationQuota(redis_client, Limited(user=1, global_=10, spend=10000))
        message_results = await asyncio.gather(
            message_quota.reserve(user_id=user_id, channel="whatsapp", estimated_cost_paise=25),
            message_quota.reserve(user_id=user_id, channel="whatsapp", estimated_cost_paise=25),
        )
        assert sum(result.allowed for result in message_results) == 1

        await redis_client.delete(*keys)
        spend_quota = NotificationQuota(redis_client, Limited(user=10, global_=10, spend=25))
        spend_results = await asyncio.gather(
            spend_quota.reserve(user_id=user_id, channel="whatsapp", estimated_cost_paise=25),
            spend_quota.reserve(user_id=user_id, channel="whatsapp", estimated_cost_paise=25),
        )
        assert sum(result.allowed for result in spend_results) == 1

        # Separate users contend for a shared channel-global cap.
        other_user = f"concurrent-quota-{uuid.uuid4()}"
        global_keys = [
            rate_limit_key("mokama", "notification:whatsapp:user", identity)
            for identity in (user_id, other_user)
        ] + [
            rate_limit_key("mokama", "notification:whatsapp:global", "whatsapp"),
            rate_limit_key("mokama", "notification:whatsapp:spend", "whatsapp"),
        ]
        await redis_client.delete(*global_keys)
        global_quota = NotificationQuota(redis_client, Limited(user=10, global_=1, spend=10000))
        global_results = await asyncio.gather(
            global_quota.reserve(user_id=user_id, channel="whatsapp", estimated_cost_paise=25),
            global_quota.reserve(user_id=other_user, channel="whatsapp", estimated_cost_paise=25),
        )
        assert sum(result.allowed for result in global_results) == 1
        keys.extend(global_keys)
    finally:
        await redis_client.delete(*keys)
        await redis_client.aclose()


async def test_ambiguous_timeout_is_uncertain_and_never_blindly_retried(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    _, notification_id, operation = await _queued_sms(sessionmaker, test_settings, uuid.uuid4())
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)

    class TimeoutAdapter(RetryingAdapter):
        timeout_seconds = 1

        async def submit(self, **kwargs: Any) -> SubmissionResult:
            self.calls += 1
            self.operation_keys.append(kwargs["operation_key"])
            await asyncio.sleep(5)
            raise AssertionError("timeout should cancel this call before return")

    adapter = TimeoutAdapter()
    worker = DeliveryWorker(
        sessionmaker,
        test_settings,
        frozen_clock,
        redis_client,
        Caps(),
        adapters={"sms": adapter},
    )
    try:
        result = await worker.run_once()
        assert result["claimed"] == 1 and result["blocked"] == 1
        row = await _delivery(sessionmaker, notification_id)
        assert row.outcome == "uncertain" and row.status == "failed"
        assert row.attempts == 1 and row.operation_key == operation
        await worker.run_once()
        assert adapter.calls == 1
    finally:
        await redis_client.aclose()


async def test_opt_out_after_materialization_blocks_provider_submission(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    user_id, notification_id, _ = await _queued_sms(sessionmaker, test_settings, uuid.uuid4())
    async with UnitOfWork(sessionmaker) as uow:
        preference = await uow.session.raw.scalar(
            select(NotificationPreference).where(
                NotificationPreference.user_id == user_id,
                NotificationPreference.channel == "sms",
            )
        )
        assert preference is not None and preference.enabled
        preference.enabled = False
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    adapter = RetryingAdapter()
    worker = DeliveryWorker(
        sessionmaker,
        test_settings,
        frozen_clock,
        redis_client,
        Caps(),
        adapters={"sms": adapter},
    )
    try:
        result = await worker.run_once()
        row = await _delivery(sessionmaker, notification_id)
        assert result["blocked"] == 1 and result["submitted"] == 0
        assert row.status == "failed" and row.outcome == "blocked"
        assert adapter.calls == 0
    finally:
        await redis_client.aclose()
