"""Real transaction-lock regression for notification stream commit ordering."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.db.models.identity import User
from app.db.models.trust_ops import Notification
from app.modules.notifications.service import NotificationService
from sqlalchemy import select

pytestmark = pytest.mark.integration


async def test_stream_sequence_follows_per_user_transaction_commit_order(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
) -> None:
    user_id = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(User(id=user_id, phone_e164=f"+916{user_id.int % 10**9:09d}"))

    service = NotificationService(sessionmaker, test_settings, frozen_clock)
    first_has_materialized = asyncio.Event()
    release_first_commit = asyncio.Event()
    second_has_started = asyncio.Event()
    positions: dict[str, int] = {}

    async def materialize(name: str, *, wait_before_commit: bool) -> None:
        async with UnitOfWork(sessionmaker) as uow:
            if name == "second":
                second_has_started.set()
            result = await service.materialize_outbox_event(
                uow.session,
                event_key=f"approval:{name}:{user_id}",
                event_type="account_approved" if name == "first" else "account_rejected",
                aggregate_id=user_id,
                payload={
                    "user_id": str(user_id),
                    "role": "worker",
                    "state": "active" if name == "first" else "rejected",
                    "language": "en",
                },
            )
            assert result is not None
            positions[name] = result[2]
            if wait_before_commit:
                first_has_materialized.set()
                await release_first_commit.wait()

    first_task = asyncio.create_task(materialize("first", wait_before_commit=True))
    await asyncio.wait_for(first_has_materialized.wait(), timeout=5)
    second_task = asyncio.create_task(materialize("second", wait_before_commit=False))
    try:
        await asyncio.wait_for(second_has_started.wait(), timeout=5)
        await asyncio.sleep(0.05)
        assert not second_task.done(), "second transaction must wait on the user's stream lock"
        release_first_commit.set()
        await asyncio.gather(first_task, second_task)
    finally:
        release_first_commit.set()
        await asyncio.gather(first_task, second_task, return_exceptions=True)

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
    assert positions == {"first": 1, "second": 2}
    assert [row.stream_seq for row in rows] == [1, 2]
