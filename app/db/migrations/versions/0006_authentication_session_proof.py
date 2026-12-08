"""Authentication session proof and phone-recovery cooldown.

Revision ID: 0006_auth_sessions
Revises: 0005_reference_data_contract
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_auth_sessions"
down_revision: str | None = "0005_reference_data_contract"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "auth_sessions",
        sa.Column("auth_method", sa.String(length=8), server_default="otp", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_auth_sessions_auth_method_valid"),
        "auth_sessions",
        "auth_method IN ('otp', 'pin')",
    )
    op.add_column("phone_change_requests", sa.Column("not_before", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("phone_change_requests", "not_before")
    op.drop_constraint(
        op.f("ck_auth_sessions_auth_method_valid"), "auth_sessions", type_="check"
    )
    op.drop_column("auth_sessions", "auth_method")
