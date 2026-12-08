"""Meta-test: the integration suite must execute, not silently skip.

Owner brief (final review, item 5): "Required integration tests are not silently
skipped in CI." Two failure modes had to be closed:

1. ``pytest -m unit`` never selected the integration files at all, so a run in
   which every integration test skipped still reported success. The marker is now
   applied by directory in ``tests/conftest.py``.
2. Every other integration test calls ``pytest.skip`` when ``DATABASE_URL`` is
   absent - correct for a developer's laptop, dangerous in CI. This test is the
   one place where a missing service is a *failure*: ``make ci-integration`` and
   the CI pytest step select ``-m "integration"``, which always includes it.

This module deliberately has no module-level ``pytestmark`` so the marker set by
``pytest_collection_modifyitems`` (including ``integration_guard``) is the only
one applied.
"""

from __future__ import annotations

import os

import pytest
import redis.asyncio as redis_asyncio
from app.core.db import REQUIRED_EXTENSIONS
from app.core.testguards import assert_safe_test_redis, redis_db_index_from_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

REQUIRED_ENV = ("DATABASE_URL", "REDIS_URL")


@pytest.mark.integration_guard
async def test_required_integration_environment_is_present() -> None:
    """Fail (never skip) when a required service URL is missing."""
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    assert not missing, (
        f"{missing} not set: the integration suite cannot run. "
        "In Arena: bash scripts/sandbox_services.sh start && "
        'eval "$(bash scripts/sandbox_services.sh env)". In CI this means the '
        "service containers failed to start."
    )


@pytest.mark.integration_guard
async def test_database_is_a_real_postgresql_16_with_extensions() -> None:
    """Fail (never skip) when the database is absent or not the required version."""
    database_url = os.environ.get("DATABASE_URL", "")
    assert database_url, "DATABASE_URL is not set; the integration suite cannot reach PostgreSQL"
    engine = create_async_engine(database_url, connect_args={"timeout": 5})
    try:
        async with engine.connect() as connection:
            version_num = (await connection.execute(text("SHOW server_version_num"))).scalar_one()
            extensions = set(
                (
                    await connection.execute(
                        text("SELECT extname FROM pg_extension WHERE extname = ANY(:n)"),
                        {"n": list(REQUIRED_EXTENSIONS)},
                    )
                ).scalars()
            )
    finally:
        await engine.dispose()

    assert int(str(version_num)) // 10000 == 16, f"expected PostgreSQL 16, saw {version_num}"
    assert extensions == set(REQUIRED_EXTENSIONS), (
        f"missing required extensions: {sorted(set(REQUIRED_EXTENSIONS) - extensions)}"
    )


@pytest.mark.integration_guard
async def test_redis_is_reachable_in_the_test_namespace() -> None:
    """Fail (never skip) when Redis is absent or points outside the test namespace."""
    redis_url = os.environ.get("REDIS_URL", "")
    assert redis_url, "REDIS_URL is not set; the integration suite cannot reach Redis"
    assert_safe_test_redis(redis_url)
    client = redis_asyncio.Redis.from_url(redis_url, socket_timeout=5, socket_connect_timeout=5)
    try:
        assert await client.ping() is True
        info = await client.info(section="server")
    finally:
        await client.aclose()

    assert str(info.get("redis_version", "")).startswith(("6.2", "7")), (
        f"unsupported Redis {info.get('redis_version')}"
    )
    assert redis_db_index_from_url(redis_url) == 1
