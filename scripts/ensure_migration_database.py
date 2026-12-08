#!/usr/bin/env python
"""Create the dedicated migration-test database if it does not already exist.

Local counterpart to the CI step that runs ``createdb``. Idempotent, so the test
gates can call it on every run.

It refuses to run unless ``MIGRATION_TEST_DATABASE_URL`` names a test database
(checked with the same guard the fixtures use), and it only ever issues
``CREATE DATABASE`` - never a drop, and never against the database that
``DATABASE_URL`` points at, because the whole point is that those differ.

Usage:
    eval "$(bash scripts/sandbox_services.sh env)"
    export MIGRATION_TEST_DATABASE_URL="$(python scripts/derive_migration_db_url.py)"
    python scripts/ensure_migration_database.py
"""

from __future__ import annotations

import asyncio
import os
import sys

from app.core.testguards import assert_safe_test_database, database_name_from_url
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine


async def _ensure(migration_url: str) -> str:
    target = make_url(migration_url)
    name = database_name_from_url(migration_url)

    async def _exists_on_admin() -> bool:
        admin = create_async_engine(
            str(target.set(database="postgres")), isolation_level="AUTOCOMMIT"
        )
        try:
            async with admin.connect() as connection:
                found = await connection.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": name},
                )
                return found.scalar_one_or_none() is not None
        finally:
            await admin.dispose()

    if await _exists_on_admin():
        return f"already present: {name}"

    # Identifiers cannot be parameterised; the name passed the guard above.
    # The owner is the role in the URL: whoever runs the tests must own the schema
    # they create, otherwise a database made by a different admin role is unusable
    # (asyncpg reports "permission denied for table alembic_version").
    owner = target.username or "current_user"
    admin = create_async_engine(str(target.set(database="postgres")), isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}" OWNER "{owner}"'))
    finally:
        await admin.dispose()
    return f"created: {name} (owner {owner})"


def main() -> int:
    migration_url = os.environ.get("MIGRATION_TEST_DATABASE_URL", "").strip()
    if not migration_url:
        raise SystemExit(
            "MIGRATION_TEST_DATABASE_URL is not set; derive it with "
            "scripts/derive_migration_db_url.py"
        )
    assert_safe_test_database(migration_url)

    shared = os.environ.get("DATABASE_URL", "").strip()
    if shared and database_name_from_url(shared) == database_name_from_url(migration_url):
        raise SystemExit(
            "MIGRATION_TEST_DATABASE_URL points at the same database as DATABASE_URL; "
            "the migration suite needs its own"
        )

    message = asyncio.run(_ensure(migration_url))
    print(f"migration database {message}")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    sys.exit(main())
