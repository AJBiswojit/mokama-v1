#!/usr/bin/env python
"""Print the dedicated migration-test database URL derived from ``DATABASE_URL``.

The migration suite runs ``downgrade base``, so it must own its database. Rather
than duplicating that name in the Makefile, CI and the test fixture, it is derived
here from ``DATABASE_URL`` by swapping the database name.

``mokama_test`` becomes ``mokama_migrations_test``. Any other name gets
``_migrations`` appended, and the result is checked against the same test-database
guard the fixtures use, so a derived name can never point at a production database.

Usage:
    eval "$(bash scripts/sandbox_services.sh env)"
    export MIGRATION_TEST_DATABASE_URL="$(python scripts/derive_migration_db_url.py)"
"""

from __future__ import annotations

import os
import sys

from app.core.testguards import assert_safe_test_database
from sqlalchemy.engine import make_url

#: Suffix appended to the database name.
MIGRATION_SUFFIX = "_migrations"


def derive(database_url: str) -> str:
    """Return the URL of the dedicated migration database for ``database_url``."""
    url = make_url(database_url)
    name = url.database or ""
    if not name:
        raise SystemExit(f"DATABASE_URL has no database name: {database_url!r}")

    if name.endswith(MIGRATION_SUFFIX + "_test"):
        # Already derived: return it unchanged so the helper is idempotent.
        derived_name = name
    elif name.endswith("_test"):
        derived_name = name[: -len("_test")] + MIGRATION_SUFFIX + "_test"
    else:
        derived_name = name + MIGRATION_SUFFIX

    derived = str(url.set(database=derived_name))
    # Reuse the fixture guard so an unsafe name is rejected here, not inside a test.
    assert_safe_test_database(derived)
    return derived


def main() -> int:
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise SystemExit(
            'DATABASE_URL is not set; run: eval "$(bash scripts/sandbox_services.sh env)"'
        )
    print(derive(database_url))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    sys.exit(main())
