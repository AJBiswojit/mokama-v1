"""Destructive-operation guards.

Part M8: "Test destructive operations against isolated test DB only. Never run
a command against production credentials." The owner brief for Prompt 00 also
requires explicit guards in code, not only in documentation.

The rule: a destructive helper (truncate, drop, seed reset, test bootstrap)
must call :func:`assert_safe_test_database` first. It accepts only a database
whose name is explicitly test-shaped (``mokama_test``, ``*_test``, ``test_*``,
``pytest_*``) and refuses everything else - including the development database
and any production URL.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

#: Database names that are unambiguously test targets.
_TEST_DB_PATTERN = re.compile(
    r"^(?:mokama_test|test_[a-z0-9_]+|[a-z0-9_]+_test|pytest_[a-z0-9_]+)$"
)

#: Names never accepted, even if they would match the pattern above.
_FORBIDDEN_DB_NAMES = frozenset(
    {"postgres", "template0", "template1", "mokama_dev", "mokama_prod", "mokama"}
)

#: Highest Redis logical database index; tests use 1.
MAX_REDIS_DB_INDEX = 15


class UnsafeTestTargetError(RuntimeError):
    """Raised when a destructive operation targets a non-test database or namespace."""


def database_name_from_url(url: str) -> str:
    """Extract the database name from a SQLAlchemy or libpq URL.

    Handles the ``postgresql+asyncpg://user:pass@host:port/dbname?opts`` shape
    used by the app and by ``scripts/sandbox_services.sh env``.
    """
    if not url or "://" not in url:
        raise UnsafeTestTargetError("cannot determine a database name from a URL without a scheme")
    path = urlsplit(url).path.lstrip("/")
    name = path.split("/")[0].split("?")[0]
    if not name:
        raise UnsafeTestTargetError("URL contains no database name")
    return name


def assert_safe_test_database(url: str) -> str:
    """Validate that ``url`` points at an isolated test database.

    Returns the database name; raises :class:`UnsafeTestTargetError` otherwise.
    Callers must not catch this in order to "continue anyway".
    """
    if not url or not url.strip():
        raise UnsafeTestTargetError("DATABASE_URL is empty; refusing a destructive operation")
    name = database_name_from_url(url)
    if not name:
        raise UnsafeTestTargetError("DATABASE_URL has no database name; refusing to continue")
    if name in _FORBIDDEN_DB_NAMES:
        raise UnsafeTestTargetError(
            f"database {name!r} is not a test database; refusing a destructive test operation"
        )
    if not _TEST_DB_PATTERN.match(name):
        raise UnsafeTestTargetError(
            f"database {name!r} does not look like an isolated test database; "
            "expected mokama_test, *_test or test_*"
        )
    return name


def redis_db_index_from_url(url: str) -> int:
    """Return the Redis database index encoded in a URL (``redis://host:6379/1``)."""
    if not url or "://" not in url:
        raise UnsafeTestTargetError("cannot determine a Redis database index from this URL")
    path = urlsplit(url).path.lstrip("/")
    if not path:
        return 0
    try:
        index = int(path.split("/")[0])
    except ValueError as exc:
        raise UnsafeTestTargetError(f"cannot parse a Redis database index from {url!r}") from exc
    if not 0 <= index <= MAX_REDIS_DB_INDEX:
        raise UnsafeTestTargetError(
            f"Redis database index {index} is outside 0-{MAX_REDIS_DB_INDEX}"
        )
    return index


def assert_safe_test_redis(url: str, *, allowed: frozenset[int] = frozenset({1})) -> int:
    """Validate that tests will use an isolated Redis logical database.

    Redis database 1 is the automated-test namespace; development uses 0
    (Part 3 of the brief), so index 0 is refused for destructive operations.
    """
    index = redis_db_index_from_url(url)
    if index not in allowed:
        raise UnsafeTestTargetError(
            f"Redis database index {index} is not a test namespace; allowed: {sorted(allowed)}"
        )
    return index
