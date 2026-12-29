"""Independent PostgreSQL-session concurrency regressions for Prompt 07."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
import redis.asyncio as redis_asyncio
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.db.models.identity import User
from app.db.models.trust_ops import Notification, NotificationDelivery, OutboxEvent
from app.modules.notifications import repository as notification_repository
from app.modules.notifications.service import NotificationService
from app.workers.outbox_publisher import OutboxPublisher
from sqlalchemy import select

pytestmark = pytest.mark.integration


async def _insert_user(sessions: Any, user_id: uuid.UUID) -> None:
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(User(id=user_id, phone_e164=f"+916{user_id.int % 10**9:09d}"))


def _notification(user_id: uuid.UUID, seq: int) -> Notification:
    return Notification(
        user_id=user_id,
        notification_type="request_received",
        title_code="notification.request_received.title",
        body_code="notification.request_received.body",
        params={},
        dedupe_key=f"concurrency:{user_id}:{seq}",
        language="en",
        template_version=1,
        rendered_title="Request received",
        rendered_body="A request was received.",
        stream_seq=seq,
    )


async def test_read_all_does_not_consume_notification_committed_after_update(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(_notification(user_id, 1))

    statement_done = asyncio.Event()
    let_read_all_commit = asyncio.Event()
    original = notification_repository.mark_all_read

    async def paused_mark_all(
        session: Any, owner: uuid.UUID, read_at: Any, *, types: Any = None
    ) -> int:
        count = await original(session, owner, read_at, types=types)
        statement_done.set()
        await let_read_all_commit.wait()
        return count

    monkeypatch.setattr(notification_repository, "mark_all_read", paused_mark_all)
    service = NotificationService(sessionmaker, test_settings, frozen_clock)
    task = asyncio.create_task(service.mark_all_read(user_id))
    try:
        await asyncio.wait_for(statement_done.wait(), timeout=5)
        # This is a distinct PostgreSQL session/transaction from the read-all UoW.
        async with UnitOfWork(sessionmaker) as uow:
            uow.session.raw.add(_notification(user_id, 2))
        let_read_all_commit.set()
        result = await task
        assert result == {"updated": 1}
    finally:
        let_read_all_commit.set()
        if not task.done():
            await task

    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.raw.scalars(
                    select(Notification)
                    .where(Notification.user_id == user_id)
                    .order_by(Notification.stream_seq)
                )
            ).all()
        )
    assert len(rows) == 2
    assert rows[0].read_at is not None
    assert rows[1].read_at is None


async def test_outbox_claim_is_single_owner_across_independent_consumers(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            OutboxEvent(
                event_key=f"approval:{user_id}",
                event_type="account_approved",
                aggregate_type="user",
                aggregate_id=user_id,
                payload={
                    "user_id": str(user_id),
                    "role": "worker",
                    "state": "active",
                    "language": "en",
                },
            )
        )

    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    claimed_and_paused = asyncio.Event()
    resume_first = asyncio.Event()
    first = OutboxPublisher(sessionmaker, test_settings, frozen_clock, redis_client)
    second = OutboxPublisher(sessionmaker, test_settings, frozen_clock, redis_client)
    original_process = first._process

    async def pause_after_claim(event_id: uuid.UUID, token: uuid.UUID, fence: int) -> Any:
        claimed_and_paused.set()
        await resume_first.wait()
        return await original_process(event_id, token, fence)

    first._process = pause_after_claim  # type: ignore[method-assign]
    try:
        first_task = asyncio.create_task(first.run_once(batch_size=1))
        await asyncio.wait_for(claimed_and_paused.wait(), timeout=5)
        # Second run_once opens its own session; the active claim lease prevents
        # a second independent consumer from materializing the same event.
        second_result = await second.run_once(batch_size=1)
        assert second_result == {"claimed": 0, "processed": 0, "failed": 0}
        resume_first.set()
        assert await first_task == {"claimed": 1, "processed": 1, "failed": 0}
    finally:
        resume_first.set()
        await redis_client.aclose()

    async with UnitOfWork(sessionmaker) as uow:
        count = await uow.session.raw.scalar(
            select(Notification.id).where(Notification.user_id == user_id)
        )
        notifications = list(
            (
                await uow.session.raw.scalars(
                    select(Notification).where(Notification.user_id == user_id)
                )
            ).all()
        )
        event = await uow.session.raw.scalar(
            select(OutboxEvent).where(OutboxEvent.aggregate_id == user_id)
        )
    assert len(notifications) == 1 and count is not None
    assert event is not None and event.status == "processed"


async def test_outbox_expired_lease_reclaims_and_rejects_stale_fence(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)
    async with UnitOfWork(sessionmaker) as uow:
        event = OutboxEvent(
            event_key=f"lease:{uuid.uuid4()}",
            event_type="account_approved",
            aggregate_type="user",
            aggregate_id=user_id,
            payload={
                "user_id": str(user_id),
                "role": "worker",
                "state": "active",
                "language": "en",
            },
        )
        uow.session.raw.add(event)
        await uow.session.flush()
        event_id = event.id

    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    publisher = OutboxPublisher(sessionmaker, test_settings, frozen_clock, redis_client)
    try:
        first = await publisher._claim(1)
        assert len(first) == 1
        first_id, first_token, first_fence = first[0]
        assert first_id == event_id and first_fence == 1
        frozen_clock.advance(seconds=test_settings.notification_claim_lease_seconds + 1)
        second = await publisher._claim(1)
        assert len(second) == 1
        second_id, second_token, second_fence = second[0]
        assert second_id == event_id and second_fence == first_fence + 1
        assert second_token != first_token

        # Worker A's former token/fence cannot materialize or acknowledge after B claims.
        assert await publisher._process(first_id, first_token, first_fence) is None
        result = await publisher._process(second_id, second_token, second_fence)
        assert result is not None
    finally:
        await redis_client.aclose()

    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get(OutboxEvent, event_id)
        notifications = list(
            (
                await uow.session.raw.scalars(
                    select(Notification).where(Notification.user_id == user_id)
                )
            ).all()
        )
    assert row is not None and row.status == "processed" and row.fencing_token == 2
    assert len(notifications) == 1


async def test_outbox_materialization_and_ack_rollback_together_then_retry_once(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)
    async with UnitOfWork(sessionmaker) as uow:
        event = OutboxEvent(
            event_key=f"atomic:{uuid.uuid4()}",
            event_type="account_approved",
            aggregate_type="user",
            aggregate_id=user_id,
            payload={
                "user_id": str(user_id),
                "role": "worker",
                "state": "active",
                "language": "en",
            },
        )
        uow.session.raw.add(event)
        await uow.session.flush()
        event_id = event.id

    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    publisher = OutboxPublisher(sessionmaker, test_settings, frozen_clock, redis_client)
    original = publisher.notifications.materialize_outbox_event

    async def materialize_then_fail(*args: Any, **kwargs: Any) -> Any:
        await original(*args, **kwargs)
        raise RuntimeError("injected between materialization and acknowledgement")

    publisher.notifications.materialize_outbox_event = materialize_then_fail  # type: ignore[method-assign]
    try:
        failed = await publisher.run_once(batch_size=1)
        assert failed == {"claimed": 1, "processed": 0, "failed": 1}
        async with UnitOfWork(sessionmaker) as uow:
            assert (
                await uow.session.raw.scalar(
                    select(Notification.id).where(Notification.user_id == user_id)
                )
                is None
            )
            row = await uow.session.raw.get(OutboxEvent, event_id)
            assert row is not None and row.status == "pending" and row.published_at is None
        publisher.notifications.materialize_outbox_event = original  # type: ignore[method-assign]
        frozen_clock.advance(days=1)
        succeeded = await publisher.run_once(batch_size=1)
        assert succeeded == {"claimed": 1, "processed": 1, "failed": 0}
    finally:
        await redis_client.aclose()

    async with UnitOfWork(sessionmaker) as uow:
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
                        NotificationDelivery.notification_id == notifications[0].id
                    )
                )
            ).all()
        )
        persisted_event = await uow.session.raw.get(OutboxEvent, event_id)
    assert len(notifications) == 1
    assert len(deliveries) == 1 and deliveries[0].channel == "in_app"
    assert (
        persisted_event is not None
        and persisted_event.status == "processed"
        and persisted_event.published_at is not None
    )


async def test_registered_arq_poller_materializes_work_when_redis_wakeup_is_lost(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    import redis.asyncio as redis_asyncio
    from app.modules.notifications.delivery import DeliveryWorker
    from app.workers.arq_app import WorkerSettings, poll_notification_work
    from app.workers.outbox_publisher import PLANNED_POLL_SECONDS

    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            OutboxEvent(
                event_key=f"durable:{uuid.uuid4()}",
                event_type="account_approved",
                aggregate_type="user",
                aggregate_id=user_id,
                payload={
                    "user_id": str(user_id),
                    "role": "worker",
                    "state": "active",
                    "language": "en",
                },
            )
        )

    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)

    class LostWakeRedis:
        async def publish(self, channel: str, message: str) -> int:
            raise OSError("simulated dropped Pub/Sub wake-up")

    class NoExternalCaps:
        async def get_fresh(self, key: str) -> Any:
            raise AssertionError(f"in-app-only event should not consult quota: {key}")

    publisher = OutboxPublisher(sessionmaker, test_settings, frozen_clock, LostWakeRedis())  # type: ignore[arg-type]
    delivery_worker = DeliveryWorker(
        sessionmaker, test_settings, frozen_clock, redis_client, NoExternalCaps(), adapters={}
    )
    assert poll_notification_work in WorkerSettings.functions
    assert PLANNED_POLL_SECONDS == 5
    try:
        outcome = await poll_notification_work(
            {
                "notification_outbox_publisher": publisher,
                "notification_delivery_worker": delivery_worker,
            }
        )
        assert outcome["outbox"] == {"claimed": 1, "processed": 1, "failed": 0}
        assert outcome["deliveries"]["claimed"] == 0
        async with UnitOfWork(sessionmaker) as uow:
            notification = await uow.session.raw.scalar(
                select(Notification).where(Notification.user_id == user_id)
            )
            event = await uow.session.raw.scalar(
                select(OutboxEvent).where(OutboxEvent.aggregate_id == user_id)
            )
        assert notification is not None
        assert event is not None and event.status == "processed"
    finally:
        await redis_client.aclose()
