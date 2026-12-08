"""Settings reads under failure, against real PostgreSQL and Redis (Prompt 03, D4/D7).

The database outage is real: a second engine points at a closed port, so every
read fails with a genuine connection refusal. Nothing in the settings service is
replaced.

Acceptance covered: a fresh snapshot survives an outage inside its TTL; an
expired snapshot with the database down raises ServiceUnavailable; gating settings
never use a cached value; missing and invalid stored values fail explicitly and
are never replaced by a default; a nullable NULL is not a missing value; a Redis
outage does not stop PostgreSQL-backed reads.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
import redis.asyncio as redis_asyncio
from app.core.errors import ServiceUnavailable
from app.modules.reference.seed import run_seed
from app.modules.reference.settings_registry import BY_KEY
from app.modules.reference.settings_service import (
    SETTINGS_CACHE_TTL_SECONDS,
    SettingsConfigurationError,
    SettingsService,
    publish_invalidation,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.integration

#: A non-gating key (cached for the TTL) and a gating key (always read fresh).
ORDINARY_KEY = "REQUEST_TTL_SECONDS"
GATING_KEY = "HOLD_BUFFER_DAYS"
#: A nullable gating key, seeded as NULL.
NULLABLE_GATING_KEY = "PROVIDER_MAX_HOLD_DAYS"


class _Clock:
    """Monotonic clock under test control."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Switchable:
    """Routes sessions to the live database, or to a closed port when ``down`` is set."""

    def __init__(self, live: Any, dead: Any) -> None:
        self.live = live
        self.dead = dead
        self.down = False

    def __call__(self) -> Any:
        return self.dead() if self.down else self.live()


@pytest.fixture
async def dead_engine() -> AsyncIterator[AsyncEngine]:
    # Port 1 is closed in the test environment, so connecting is refused immediately.
    engine = create_async_engine("postgresql+asyncpg://mokama:mokama@127.0.0.1:1/mokama_test")
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def seeded(sessionmaker: Any, truncate_tables: None) -> Any:
    await run_seed(sessionmaker, apply=True)
    return sessionmaker


async def _set_value(sessionmaker: Any, key: str, json_literal: str) -> None:
    """Write a raw JSON value into one setting, as an operator would."""
    async with sessionmaker() as session, session.begin():
        await session.execute(
            text("UPDATE settings SET value = CAST(:v AS jsonb) WHERE key = :k"),
            {"k": key, "v": json_literal},
        )


async def _delete_setting(sessionmaker: Any, key: str) -> None:
    async with sessionmaker() as session, session.begin():
        await session.execute(text("DELETE FROM settings WHERE key = :k"), {"k": key})


# ------------------------------------------------------------ outage behaviour
async def test_fresh_snapshot_survives_a_database_outage_inside_its_ttl(
    seeded: Any, dead_engine: AsyncEngine
) -> None:
    clock = _Clock()
    dead = async_sessionmaker(dead_engine, expire_on_commit=False)
    switch = _Switchable(seeded, dead)
    service = SettingsService(cast(Any, switch), monotonic=clock)
    assert await service.get(ORDINARY_KEY) == 600
    loads_before = service.db_loads

    switch.down = True
    clock.now += SETTINGS_CACHE_TTL_SECONDS - 1
    assert await service.get(ORDINARY_KEY) == 600
    assert service.db_loads == loads_before, "a fresh snapshot must not touch the database"


async def test_expired_snapshot_with_the_database_down_is_service_unavailable(
    seeded: Any, dead_engine: AsyncEngine
) -> None:
    clock = _Clock()
    dead = async_sessionmaker(dead_engine, expire_on_commit=False)
    switch = _Switchable(seeded, dead)
    service = SettingsService(cast(Any, switch), monotonic=clock)
    await service.get(ORDINARY_KEY)

    switch.down = True
    clock.now += SETTINGS_CACHE_TTL_SECONDS + 1
    with pytest.raises(ServiceUnavailable) as excinfo:
        await service.get(ORDINARY_KEY)
    assert excinfo.value.details == {"reason": "settings_unavailable"}


async def test_gating_setting_is_unavailable_while_the_database_is_down(
    seeded: Any, dead_engine: AsyncEngine
) -> None:
    """A gating key never falls back to a cached value, even inside the TTL."""
    clock = _Clock()
    dead = async_sessionmaker(dead_engine, expire_on_commit=False)
    switch = _Switchable(seeded, dead)
    service = SettingsService(cast(Any, switch), monotonic=clock)
    assert await service.get(GATING_KEY) == 5

    switch.down = True
    with pytest.raises(ServiceUnavailable):
        await service.get(GATING_KEY)


async def test_redis_outage_does_not_prevent_postgres_backed_reads(seeded: Any) -> None:
    """Reads never touch Redis: an unreachable Redis leaves settings readable."""
    # redis-py declares from_url without annotations; cast keeps strict mypy honest.
    dead_redis = cast(Any, redis_asyncio).from_url(
        "redis://127.0.0.1:1/1", socket_connect_timeout=0.5
    )
    try:
        assert await publish_invalidation(dead_redis) is False
    finally:
        await dead_redis.aclose()
    service = SettingsService(seeded, monotonic=_Clock())
    assert await service.get(ORDINARY_KEY) == 600
    assert await service.get(GATING_KEY) == 5


# ------------------------------------------------------------ freshness rules
async def test_gating_settings_see_a_committed_change_at_once_and_ordinary_ones_wait(
    seeded: Any,
) -> None:
    """The documented freshness rule, measured on real rows."""
    assert BY_KEY[GATING_KEY].gating
    assert not BY_KEY[ORDINARY_KEY].gating
    clock = _Clock()
    service = SettingsService(seeded, monotonic=clock)
    await service.get(GATING_KEY)
    await service.get(ORDINARY_KEY)

    await _set_value(seeded, GATING_KEY, "7")
    await _set_value(seeded, ORDINARY_KEY, "900")
    assert await service.get(GATING_KEY) == 7, "gating must reflect the commit immediately"
    assert await service.get(ORDINARY_KEY) == 600, "ordinary reads are cached within the TTL"

    clock.now += SETTINGS_CACHE_TTL_SECONDS + 1
    assert await service.get(ORDINARY_KEY) == 900, "the TTL bounds staleness"


# ------------------------------------------------------ missing and invalid values
async def test_a_missing_mandatory_setting_fails_explicitly(seeded: Any) -> None:
    await _delete_setting(seeded, ORDINARY_KEY)
    service = SettingsService(seeded, monotonic=_Clock())
    with pytest.raises(SettingsConfigurationError) as excinfo:
        await service.get(ORDINARY_KEY)
    assert excinfo.value.details == {"reason": "missing"}


async def test_a_missing_gating_setting_fails_explicitly(seeded: Any) -> None:
    await _delete_setting(seeded, GATING_KEY)
    service = SettingsService(seeded, monotonic=_Clock())
    with pytest.raises(SettingsConfigurationError) as excinfo:
        await service.get(GATING_KEY)
    assert excinfo.value.details == {"reason": "missing"}


async def test_a_nullable_setting_is_null_not_missing(seeded: Any) -> None:
    """Nullable is distinct from missing: a seeded NULL reads as None, without error."""
    service = SettingsService(seeded, monotonic=_Clock())
    assert await service.get(NULLABLE_GATING_KEY) is None
    await _delete_setting(seeded, NULLABLE_GATING_KEY)
    with pytest.raises(SettingsConfigurationError):
        await service.get(NULLABLE_GATING_KEY)


async def test_an_invalid_stored_value_is_rejected_and_never_replaced_by_the_default(
    seeded: Any,
) -> None:
    """A wrong type must not coerce or fall back to the registry default (D4)."""
    await _set_value(seeded, ORDINARY_KEY, '"600"')  # a string, not an integer
    service = SettingsService(seeded, monotonic=_Clock())
    with pytest.raises(SettingsConfigurationError) as excinfo:
        await service.get(ORDINARY_KEY)
    assert excinfo.value.details == {"reason": "invalid"}
    async with seeded() as session:
        stored = await session.scalar(
            text("SELECT value FROM settings WHERE key = :k"), {"k": ORDINARY_KEY}
        )
    assert stored == "600", "the operator's stored value is left as it was"


async def test_an_out_of_bounds_stored_value_is_rejected(seeded: Any) -> None:
    minimum = BY_KEY[ORDINARY_KEY].minimum
    assert minimum is not None
    await _set_value(seeded, ORDINARY_KEY, str(int(minimum) - 1))
    service = SettingsService(seeded, monotonic=_Clock())
    with pytest.raises(SettingsConfigurationError) as excinfo:
        await service.get(ORDINARY_KEY)
    assert excinfo.value.details == {"reason": "invalid"}


async def test_json_null_in_a_non_nullable_setting_is_invalid_not_null(seeded: Any) -> None:
    await _set_value(seeded, ORDINARY_KEY, "null")
    service = SettingsService(seeded, monotonic=_Clock())
    with pytest.raises(SettingsConfigurationError) as excinfo:
        await service.get(ORDINARY_KEY)
    assert excinfo.value.details == {"reason": "invalid"}
