"""infrastructure: idempotency_keys

Revision ID: 0001_idempotency_keys
Revises:
Create Date: 2026-12-08

OWNERSHIP - read before adding a migration
==========================================

This is the **first** Alembic revision in the project and it is owned by
**Prompt 01 (Core platform)**. It creates exactly one table: the
``idempotency_keys`` infrastructure table specified by Part D line 235.

* It contains **no business tables**. Jobs, users, escrow, disputes, payments,
  notifications and the Honour Score all arrive in **Prompt 02** and later.
* **Prompt 02 must not create or alter this table.** Its revision chain starts
  at ``0001_idempotency_keys``; ``alembic revision --autogenerate`` will see the
  table already exists because ``app.db.models`` imports the model.
* Any future change to this table needs its own new revision, with a decision
  entry in ``docs/DECISIONS.md``. Editing this file after it has been applied
  anywhere breaks the chain.

Columns beyond Part D's list are documented in
``app/db/models/idempotency.py``; they implement the atomic reservation with
fencing and lease that the owner required for Prompt 01.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0001_idempotency_keys"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the idempotency infrastructure table."""
    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.String(length=255), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("route", sa.String(length=200), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("response_body", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("response_headers", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "state",
            sa.String(length=16),
            server_default="in_progress",
            nullable=False,
        ),
        sa.Column("owner_token", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("attempt", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        # Part D: UNIQUE (user_id, route, key). Expressed as the primary key so
        # there is exactly one index enforcing it. Constraint names below are
        # bare because Base.metadata's naming convention prefixes
        # ``ck_<table>_`` automatically; passing the full name would double it.
        sa.PrimaryKeyConstraint("key", "user_id", "route", name="pk_idempotency_keys"),
        sa.CheckConstraint(
            "state IN ('in_progress', 'completed')",
            name="idempotency_state_valid",
        ),
        sa.CheckConstraint(
            "(state = 'completed') = (response_status IS NOT NULL)",
            name="idempotency_completed_has_response",
        ),
        sa.CheckConstraint(
            "expires_at > created_at",
            name="idempotency_expiry_after_creation",
        ),
        sa.CheckConstraint(
            "lease_expires_at <= expires_at",
            name="idempotency_lease_within_expiry",
        ),
    )
    # Sweep of expired records (24 h replay window).
    op.create_index(
        "ix_idempotency_keys_expires_at",
        "idempotency_keys",
        ["expires_at"],
        unique=False,
    )
    # Reclaim of stale in-progress reservations only.
    op.create_index(
        "ix_idempotency_keys_lease",
        "idempotency_keys",
        ["lease_expires_at"],
        unique=False,
        postgresql_where=sa.text("state = 'in_progress'"),
    )


def downgrade() -> None:
    """Drop the table and its indexes.

    Deliberately complete: ``alembic downgrade base`` must work on an empty
    database so the migration round trip is testable.
    """
    op.drop_index(
        "ix_idempotency_keys_lease",
        table_name="idempotency_keys",
        postgresql_where=sa.text("state = 'in_progress'"),
    )
    op.drop_index("ix_idempotency_keys_expires_at", table_name="idempotency_keys")
    op.drop_table("idempotency_keys")
