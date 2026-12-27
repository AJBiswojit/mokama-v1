"""Prompt 16 hourly work execution: clock-in confirmation actor and no-show
declaration timestamp provenance on ``hourly_sessions``.

Historical rows and earlier migrations are never rewritten. Both columns are
nullable provenance additions mirroring ``work_days``. Downgrade refuses
while Prompt 16 provenance facts exist.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_hourly_work_execution"
down_revision: str | None = "0007_work_execution"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "hourly_sessions",
        sa.Column("clock_in_confirmed_by", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "hourly_sessions",
        sa.Column("no_show_declared_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_hourly_sessions_clock_in_confirmed_by_valid",
        "hourly_sessions",
        "clock_in_confirmed_by IS NULL OR "
        "clock_in_confirmed_by IN ('worker', 'employer', 'system', 'admin')",
    )
    op.create_check_constraint(
        "ck_hourly_sessions_no_show_declared_coherent",
        "hourly_sessions",
        "status <> 'NO_SHOW' OR no_show_declared_at IS NOT NULL",
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_facts = bind.execute(
        sa.text(
            "SELECT 1 FROM hourly_sessions "
            "WHERE clock_in_confirmed_by IS NOT NULL OR no_show_declared_at IS NOT NULL "
            "LIMIT 1"
        )
    ).first()
    if has_facts is not None:
        raise RuntimeError(
            "Cannot downgrade 0008_hourly_work_execution while hourly provenance facts exist"
        )
    op.drop_constraint(
        "ck_hourly_sessions_no_show_declared_coherent",
        "hourly_sessions",
        type_="check",
    )
    op.drop_constraint(
        "ck_hourly_sessions_clock_in_confirmed_by_valid",
        "hourly_sessions",
        type_="check",
    )
    op.drop_column("hourly_sessions", "no_show_declared_at")
    op.drop_column("hourly_sessions", "clock_in_confirmed_by")
