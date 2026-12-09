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
    op.add_column(
        "users", sa.Column("pin_recovery_required", sa.Boolean(), server_default=sa.false(), nullable=False)
    )
    op.create_check_constraint(
        op.f("ck_auth_sessions_auth_method_valid"),
        "auth_sessions",
        "auth_method IN ('otp', 'pin')",
    )
    op.add_column("phone_change_requests", sa.Column("not_before", sa.DateTime(timezone=True)))
    op.add_column(
        "phone_change_requests", sa.Column("new_phone_verified_at", sa.DateTime(timezone=True))
    )
    op.add_column("phone_change_requests", sa.Column("notice_sent_at", sa.DateTime(timezone=True)))
    # Prompt 04 registration creates genuinely incomplete placeholders. Do not
    # invent employer type or consent grant time to satisfy legacy NOT NULLs.
    op.alter_column("employer_profiles", "employer_type", existing_type=sa.String(length=24), nullable=True)
    op.alter_column("consents", "granted_at", existing_type=sa.DateTime(timezone=True), nullable=True)


def downgrade() -> None:
    # PostgreSQL will refuse safely if Prompt 04 incomplete placeholders exist.
    op.alter_column("consents", "granted_at", existing_type=sa.DateTime(timezone=True), nullable=False)
    op.alter_column("employer_profiles", "employer_type", existing_type=sa.String(length=24), nullable=False)
    op.drop_column("phone_change_requests", "notice_sent_at")
    op.drop_column("phone_change_requests", "new_phone_verified_at")
    op.drop_column("phone_change_requests", "not_before")
    op.drop_constraint(
        op.f("ck_auth_sessions_auth_method_valid"), "auth_sessions", type_="check"
    )
    op.drop_column("users", "pin_recovery_required")
    op.drop_column("auth_sessions", "auth_method")
