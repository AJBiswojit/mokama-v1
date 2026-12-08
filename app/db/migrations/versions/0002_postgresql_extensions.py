"""Install PostgreSQL extensions required by V3 schema constraints.

Revision ID: 0002_postgresql_extensions
Revises: 0001_idempotency_keys

These database-level extensions are provisioned as shared capabilities. Downgrade
intentionally leaves them installed: another schema or database-level feature may
already depend on them, and dropping a shared extension is not a safe reversible
schema operation.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_postgresql_extensions"
down_revision: str | None = "0001_idempotency_keys"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REQUIRED_EXTENSIONS = ("pgcrypto", "btree_gist", "pg_trgm", "citext")


def upgrade() -> None:
    """Create all four required extensions before any business tables."""
    for extension in _REQUIRED_EXTENSIONS:
        op.execute(f'CREATE EXTENSION IF NOT EXISTS "{extension}"')


def downgrade() -> None:
    """Keep shared extensions installed; no application objects are retained here."""
