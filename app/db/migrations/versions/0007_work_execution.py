"""Prompt 15 daily work execution: no-show provenance, wage-due coherence,
one pending wage proposal per unit, and allowlist-protected job-site coords.

Historical Prompts 12-14 rows, snapshots, tranches, ledger groups and Honour
history are never rewritten. The new columns are nullable/provenance-only and
the runtime grants are unchanged. Downgrade refuses whenever Prompt 15
execution facts exist, mirroring the 0006 guard style.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_work_execution"
down_revision: str | None = "0006_escrow_lifecycle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "work_days",
        sa.Column("no_show_declared_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_work_days_no_show_declared_coherent",
        "work_days",
        "status <> 'NO_SHOW' OR no_show_declared_at IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_work_days_due_nonnegative",
        "work_days",
        "agreed_wage_paise + wage_adjustment_paise >= 0",
    )
    op.create_check_constraint(
        "ck_hourly_sessions_due_nonnegative",
        "hourly_sessions",
        "computed_amount_paise + wage_adjustment_paise >= 0",
    )
    op.create_index(
        "uq_wage_proposals_one_pending_day",
        "wage_proposals",
        ["work_day_id"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING' AND work_day_id IS NOT NULL"),
    )
    op.create_index(
        "uq_wage_proposals_one_pending_session",
        "wage_proposals",
        ["session_id"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING' AND session_id IS NOT NULL"),
    )
    # Optional arrival location check (owner decision C2): employer-asserted
    # job-site coordinates, stored only when an operator supplies them. They
    # are allowlist-protected: no API schema, snapshot or projection exposes
    # them, and raw worker coordinates are never persisted anywhere.
    op.add_column("jobs", sa.Column("site_latitude", sa.Double(), nullable=True))
    op.add_column("jobs", sa.Column("site_longitude", sa.Double(), nullable=True))
    op.create_check_constraint(
        "ck_jobs_site_coordinates_pair",
        "jobs",
        "(site_latitude IS NULL AND site_longitude IS NULL) "
        "OR (site_latitude IS NOT NULL AND site_longitude IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_jobs_site_latitude_range",
        "jobs",
        "site_latitude IS NULL OR site_latitude BETWEEN -90 AND 90",
    )
    op.create_check_constraint(
        "ck_jobs_site_longitude_range",
        "jobs",
        "site_longitude IS NULL OR site_longitude BETWEEN -180 AND 180",
    )


def downgrade() -> None:
    op.execute(
        """DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM work_days WHERE no_show_declared_at IS NOT NULL)
         OR EXISTS (SELECT 1 FROM wage_proposals)
         OR EXISTS (SELECT 1 FROM jobs
                    WHERE site_latitude IS NOT NULL OR site_longitude IS NOT NULL) THEN
        RAISE EXCEPTION 'downgrade 0007 would discard Prompt 15 work-execution history';
      END IF;
    END $$"""
    )
    op.drop_constraint("ck_jobs_site_longitude_range", "jobs", type_="check")
    op.drop_constraint("ck_jobs_site_latitude_range", "jobs", type_="check")
    op.drop_constraint("ck_jobs_site_coordinates_pair", "jobs", type_="check")
    op.drop_column("jobs", "site_longitude")
    op.drop_column("jobs", "site_latitude")
    op.drop_index("uq_wage_proposals_one_pending_session", table_name="wage_proposals")
    op.drop_index("uq_wage_proposals_one_pending_day", table_name="wage_proposals")
    op.drop_constraint("ck_hourly_sessions_due_nonnegative", "hourly_sessions", type_="check")
    op.drop_constraint("ck_work_days_due_nonnegative", "work_days", type_="check")
    op.drop_constraint("ck_work_days_no_show_declared_coherent", "work_days", type_="check")
    op.drop_column("work_days", "no_show_declared_at")
