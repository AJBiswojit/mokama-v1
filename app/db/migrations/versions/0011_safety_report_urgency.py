"""Prompt 18 final closure (E-14): persisted safety-report urgency.

The owner-approved E-14 catalogue derives report urgency server-side
(``unsafe_workplace``/``violence`` always urgent; ``harassment`` urgent only
when immediate danger is indicated). Urgency was previously recomputed from
the free-form category string at read time, which cannot represent the
harassment case and cannot support the durable ordinary-report quota
(10/account/Asia-Kolkata day) that counts only non-urgent reports. This
migration persists the server-derived fact:

1. ``user_reports.urgent`` (NOT NULL DEFAULT false) with a coherence CHECK:
   an urgent row must carry a mandatory-urgent category or ``harassment``.
2. Backfill from the legacy derivation (case-insensitive ``unsafe_workplace``
   / ``safety_urgent`` / ``violence``), so historical urgent routing reads
   identically after upgrade.

Downgrade refuses while any urgent report exists, so an accepted urgent
incident is never silently reclassified as ordinary. Single head on top of
``0010_admin_ops``; adds no tables.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0011_safety_report_urgency"
down_revision: str | None = "0010_admin_ops"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_URGENT_CHECK = "ck_user_reports_urgent_coherent"


def upgrade() -> None:
    op.execute(
        """ALTER TABLE public.user_reports
           ADD COLUMN urgent boolean NOT NULL DEFAULT false"""
    )
    op.execute(
        """COMMENT ON COLUMN public.user_reports.urgent IS
           'Server-derived E-14 urgency at acceptance; drives immediate support routing.'"""
    )
    # Legacy derivation, case-insensitive (the pre-E-14 router compared
    # lower(category) against {'unsafe_workplace', 'safety_urgent'}).
    op.execute(
        """UPDATE public.user_reports SET urgent = true
           WHERE lower(category) IN ('unsafe_workplace', 'safety_urgent', 'violence')"""
    )
    op.execute(
        f"""ALTER TABLE public.user_reports ADD CONSTRAINT {_URGENT_CHECK}
            CHECK (NOT urgent
                   OR lower(category) IN ('unsafe_workplace', 'violence', 'harassment'))"""
    )


def downgrade() -> None:
    op.execute(
        """DO $$ BEGIN
       IF EXISTS (SELECT 1 FROM public.user_reports WHERE urgent)
       THEN RAISE EXCEPTION 'downgrade 0011 would lose urgent-report facts'
            USING ERRCODE = '55000';
       END IF;
       END $$"""
    )
    op.execute(f"ALTER TABLE public.user_reports DROP CONSTRAINT {_URGENT_CHECK}")
    op.execute("ALTER TABLE public.user_reports DROP COLUMN urgent")
