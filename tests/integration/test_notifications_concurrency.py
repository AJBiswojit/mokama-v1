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
from app.db.models.trust_ops import Notification, OutboxEvent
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

    async def paused_mark_all(session: Any, owner: uuid.UUID, read_at: Any) -> int:
        count = await original(session, owner, read_at)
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
