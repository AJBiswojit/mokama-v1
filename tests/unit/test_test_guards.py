"""Test-database and test-namespace isolation guards.

Part M8 and the owner brief both require that a test run can never be pointed at
development or production data. These tests prove the guards fail closed.
"""

from __future__ import annotations

import pytest
from app.core.testguards import (
    MAX_REDIS_DB_INDEX,
    UnsafeTestTargetError,
    assert_safe_test_database,
    assert_safe_test_redis,
    database_name_from_url,
    redis_db_index_from_url,
)

TEST_URL = "postgresql+asyncpg://postgres@127.0.0.1:5432/mokama_test"
DEV_URL = "postgresql+asyncpg://postgres@127.0.0.1:5432/mokama_dev"


@pytest.mark.parametrize(
    "url",
    [
        TEST_URL,
        "postgresql+asyncpg://postgres@127.0.0.1:5432/pytest_mokama",
        "postgresql+asyncpg://user:pw@db.internal:5432/test_jobs?ssl=require",
        "postgresql://localhost/mokama_test",
    ],
)
def test_safe_test_database_urls_are_accepted(url: str) -> None:
    assert assert_safe_test_database(url)


@pytest.mark.parametrize(
    "url",
    [
        DEV_URL,
        "postgresql+asyncpg://postgres@127.0.0.1:5432/postgres",
        "postgresql+asyncpg://postgres@127.0.0.1:5432/mokama_prod",
        "postgresql+asyncpg://prod-user:secret@prod-db.example.com:5432/mokama",
        "postgresql+asyncpg://postgres@127.0.0.1:5432/template1",
        "postgresql+asyncpg://prod-db.example.com/mokama_app",
        "",
        "not-a-url",
    ],
)
def test_unsafe_targets_are_refused(url: str) -> None:
    with pytest.raises(UnsafeTestTargetError):
        assert_safe_test_database(url)


def test_guard_never_leaks_credentials_in_its_error() -> None:
    with pytest.raises(UnsafeTestTargetError) as excinfo:
        assert_safe_test_database(
            "postgresql+asyncpg://user:topsecret@prod.example.com:5432/mokama_dev"
        )
    assert "topsecret" not in str(excinfo.value)


def test_database_name_parsing() -> None:
    assert database_name_from_url(TEST_URL) == "mokama_test"
    assert database_name_from_url("postgresql://localhost/mokama_dev?options=x") == "mokama_dev"
    with pytest.raises(UnsafeTestTargetError):
        database_name_from_url("postgresql://host-without-path")


@pytest.mark.parametrize("url", ["redis://127.0.0.1:6379/1", "redis://:pw@redis:6379/1"])
def test_test_redis_namespace_is_accepted(url: str) -> None:
    assert assert_safe_test_redis(url) == 1


@pytest.mark.parametrize(
    "url", ["redis://127.0.0.1:6379/0", "redis://redis:6379", "redis://redis:6379/5"]
)
def test_non_test_redis_namespaces_are_refused(url: str) -> None:
    with pytest.raises(UnsafeTestTargetError):
        assert_safe_test_redis(url)


def test_redis_index_parsing_and_bounds() -> None:
    assert redis_db_index_from_url("redis://127.0.0.1:6379/1") == 1
    assert redis_db_index_from_url("redis://127.0.0.1:6379") == 0
    with pytest.raises(UnsafeTestTargetError):
        redis_db_index_from_url(f"redis://127.0.0.1:6379/{MAX_REDIS_DB_INDEX + 1}")
    with pytest.raises(UnsafeTestTargetError):
        redis_db_index_from_url("redis://127.0.0.1:6379/not-a-number")


def test_conftest_refuses_the_development_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """The session fixture in conftest must reject mokama_dev, not use it."""
    from tests import conftest

    monkeypatch.setenv("DATABASE_URL", DEV_URL)
    with pytest.raises(UnsafeTestTargetError):
        conftest.test_database_url.__wrapped__()  # type: ignore[attr-defined]
