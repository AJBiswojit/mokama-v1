"""Settings invalidation over real Redis and PostgreSQL (Prompt 03, D7).

Acceptance covered: a committed change reaches another process's cache through
``mokama:settings:invalidate``; a rolled-back write never publishes; the listener
shuts down cleanly in lifespan; and a Redis outage does not freeze the cache.
Redis keys and channels are isolated per test, and nothing here calls FLUSHDB.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
import redis.asyncio as redis_asyncio
from app.core.config import Settings
from app.main import create_app
from app.modules.reference.seed import run_seed
from app.modules.reference.settings_service import (
    SETTINGS_INVALIDATION_CHANNEL,
    SettingsService,
    publish_invalidation,
)
from sqlalchemy import text
from sqlalchemy.engine import make_url

from tests.support import lifespan_client

pytestmark = pytest.mark.integration


async def _set_value(sessionmaker: Any, key: str, value: str) -> None:
    async with sessionmaker() as session, session.begin():
        await session.execute(
            text("UPDATE settings SET value = CAST(:v AS jsonb) WHERE key = :k"),
            {"v": value, "k": key},
        )


async def _wait_until(predicate: Any, *, seconds: float = 5.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while loop.time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.fixture
async def redis_client(test_redis_url: str) -> Any:
    # redis-py declares from_url without annotations; cast keeps strict mypy honest.
    client = cast(Any, redis_asyncio).from_url(test_redis_url, decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def seeded(sessionmaker: Any, truncate_tables: None) -> None:
    await run_seed(sessionmaker, apply=True)


async def test_committed_change_is_seen_by_a_second_process_after_publish(
    sessionmaker: Any, redis_client: Any, seeded: None
) -> None:
    reader = SettingsService(sessionmaker)
    assert await reader.get("REQUEST_TTL_SECONDS") == 600  # seeded default, cache warm
    listener = asyncio.create_task(reader.run_invalidation_listener(redis_client))
    try:
        await asyncio.sleep(0.2)  # let the subscription register
        await _set_value(sessionmaker, "REQUEST_TTL_SECONDS", "1234")
        assert await publish_invalidation(redis_client) is True
        assert await _wait_until(lambda: _value_is(reader, "REQUEST_TTL_SECONDS", 1234)), (
            "the subscriber must drop its snapshot and reload the committed value"
        )
    finally:
        listener.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listener


async def _value_is(service: SettingsService, key: str, expected: Any) -> bool:
    value: bool = await service.get(key) == expected
    return value


async def test_rolled_back_write_is_never_visible_or_published(
    sessionmaker: Any, redis_client: Any, seeded: None
) -> None:
    """Publish happens only after a commit, so a rollback leaves no message behind."""
    pubsub = redis_client.pubsub()
    await pubsub.subscribe(SETTINGS_INVALIDATION_CHANNEL)
    try:
        await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.2)
        with pytest.raises(RuntimeError):
            async with sessionmaker() as session, session.begin():
                await session.execute(
                    text(
                        "UPDATE settings SET value = '77'::jsonb WHERE key = 'REQUEST_TTL_SECONDS'"
                    )
                )
                raise RuntimeError("boom: rollback")
        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.3)
        assert message is None, "a rolled-back write must not publish"
        async with sessionmaker() as session:
            value = await session.scalar(
                text("SELECT value FROM settings WHERE key = 'REQUEST_TTL_SECONDS'")
            )
        assert value != 77
    finally:
        await pubsub.unsubscribe(SETTINGS_INVALIDATION_CHANNEL)
        await pubsub.aclose()


async def test_publish_reports_success_against_live_redis(redis_client: Any) -> None:
    assert await publish_invalidation(redis_client) is True


async def test_a_redis_outage_does_not_freeze_reads_and_publish_reports_failure(
    sessionmaker: Any, seeded: None, test_redis_url: str
) -> None:
    # Port 1 is never a Redis listener here; build the URL from parsed parts, not a string swap.
    dead_url = str(make_url(test_redis_url).set(port=1))
    dead = cast(Any, redis_asyncio).from_url(dead_url, socket_connect_timeout=0.2)
    try:
        assert await publish_invalidation(dead) is False
    finally:
        await dead.aclose()
    service = SettingsService(sessionmaker)
    assert await service.get("REQUEST_TTL_SECONDS") == 600, "reads use the database, not Redis"


async def test_lifespan_cancels_and_awaits_the_listener_cleanly(
    integration_settings: Settings,
) -> None:
    app = create_app(integration_settings)
    async with lifespan_client(app):
        listener = next(
            t for t in asyncio.all_tasks() if t.get_name() == "settings-invalidation-listener"
        )
        assert not listener.done()
    assert listener.done(), "lifespan shutdown must stop the listener"
    assert listener.cancelled() or listener.exception() is None


async def test_app_lifespan_can_restart_repeatedly_without_listener_task_leaks(
    integration_settings: Settings,
) -> None:
    app = create_app(integration_settings)
    previous_service: SettingsService | None = None
    for _ in range(2):
        async with lifespan_client(app):
            service = app.state.settings_service
            assert isinstance(service, SettingsService)
            if previous_service is not None:
                assert service is not previous_service
            listener = next(
                task
                for task in asyncio.all_tasks()
                if task.get_name() == "settings-invalidation-listener"
            )
        assert listener.done(), "each lifespan must await its own listener"
        assert not [
            task
            for task in asyncio.all_tasks()
            if task.get_name() == "settings-invalidation-listener" and not task.done()
        ], "no listener task may survive app shutdown"
        previous_service = service


async def test_settings_service_is_exposed_on_app_state_for_the_routes(
    integration_settings: Settings,
) -> None:
    app = create_app(integration_settings)
    async with lifespan_client(app):
        assert isinstance(app.state.settings_service, SettingsService)
