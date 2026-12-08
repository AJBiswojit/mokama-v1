"""Shared test foundation (PROMPT 00 item 9).

Design rules taken from docs/SANDBOX.md and Part M8:

* Tests read ``DATABASE_URL`` and ``REDIS_URL`` from the environment. Nothing
  here starts, stops or requires Docker or testcontainers.
* Every destructive action goes through :mod:`app.core.testguards`, so a run
  pointed at the development or production database fails loudly instead of
  truncating it.
* Integration tests use *real* PostgreSQL and Redis and skip (never silently
  pass) when the services are absent.

Prompt 01 extends this file with the isolated-schema fixture, factories and the
FrozenClock fixture.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from app.core.config import AppEnv, PaymentMode, Settings, StorageBackend, reset_settings_cache
from app.core.testguards import (
    UnsafeTestTargetError,
    assert_safe_test_database,
    assert_safe_test_redis,
    database_name_from_url,
    redis_db_index_from_url,
)

REQUIRED_ENV_VARS = ("DATABASE_URL", "REDIS_URL")


def pytest_configure(config: pytest.Config) -> None:
    """Register markers used by the suite (also declared in pyproject.toml)."""
    config.addinivalue_line("markers", "integration: needs real PostgreSQL and Redis")
    config.addinivalue_line("markers", "unit: pure logic, no external services")


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """Return ``DATABASE_URL``, validated as an isolated test database."""
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        pytest.skip('DATABASE_URL is not set; run: eval "$(bash scripts/sandbox_services.sh env)"')
    assert_safe_test_database(url)
    return url


@pytest.fixture(scope="session")
def test_redis_url() -> str:
    """Return ``REDIS_URL``, validated as the isolated test namespace (db 1)."""
    url = os.environ.get("REDIS_URL", "")
    if not url:
        pytest.skip('REDIS_URL is not set; run: eval "$(bash scripts/sandbox_services.sh env)"')
    try:
        assert_safe_test_redis(url)
    except UnsafeTestTargetError as exc:  # pragma: no cover - environment misuse
        pytest.fail(f"refusing to run tests against a non-test Redis namespace: {exc}")
    return url


@pytest.fixture(scope="session")
def dev_database_name() -> str:
    """The development database name, used by guard tests to prove it is refused."""
    return "mokama_dev"


@pytest.fixture
def test_settings(test_database_url: str, test_redis_url: str) -> Settings:
    """Settings object pinned to the sandbox test services."""
    return Settings(
        app_env=AppEnv.TEST,
        database_url=test_database_url,
        redis_url=test_redis_url,
        payment_mode=PaymentMode.MOCK,
        storage_backend=StorageBackend.LOCAL,
        allowed_origins=["http://localhost:3000"],
    )


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Iterator[None]:
    """Never let one test inherit another test's cached configuration."""
    reset_settings_cache()
    yield
    reset_settings_cache()


@pytest.fixture
def app_client_app(test_settings: Settings) -> object:
    """An ASGI app wired to the real sandbox services.

    Building the app does not open connections (the lifespan does), so this is a
    plain fixture; use it for tests that only inspect routes/state.
    """
    from app.main import create_app

    return create_app(test_settings)


def url_database_name(url: str) -> str:
    """Small helper re-exported for tests that assert on URL parsing."""
    return database_name_from_url(url)


def url_redis_index(url: str) -> int:
    return redis_db_index_from_url(url)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Apply the ``unit``/``integration`` markers by directory.

    Two reasons this lives here rather than as module-level ``pytestmark``:

    * ``pytest -m unit`` must be a complete gate, so integration files have to be
      excluded explicitly (otherwise they simply were not selected, and a run
      where every integration test skipped still looked successful);
    * the ``integration_guard`` module must be selected by ``-m integration``
      even though a desktop-style skip would normally deselect nothing.

    A module that marks itself (``pytestmark = pytest.mark.integration``) keeps
    its own marker; the directory marker is added additively.
    """
    for item in items:
        path = str(item.fspath).replace("\\", "/")
        if "tests/unit/" in path:
            if not item.get_closest_marker("unit"):
                item.add_marker(pytest.mark.unit)
        elif "tests/integration/" in path and not item.get_closest_marker("integration"):
            item.add_marker(pytest.mark.integration)
