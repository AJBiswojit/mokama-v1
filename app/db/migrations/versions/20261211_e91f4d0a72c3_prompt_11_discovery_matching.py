"""Prompt 11: interest activation history and discovery query support.

Revision ID: e91f4d0a72c3
Revises: b4d19c73ae62

Prompt 11 owns worker discovery, ranking, automatic match blasts, the worker
job feed and job interests. This migration adds only what those binding
contracts genuinely require; no matching, interest or availability history is
fabricated and no existing row is rewritten:

* ``job_interest_events`` — append-only interest transition history. The
  ``UNIQUE (job_id, worker_id)`` relationship row cannot represent a second
  activation (reactivation overwrites the relationship's only timestamp), so
  the binding daily interest quota must count *activation occurrences* from a
  durable occurrence record. This is the smallest justified structure: an
  event/history table in the established ``job_status_events`` tradition, not
  a second relationship table. Runtime privileges are ``SELECT, INSERT`` only,
  matching the append-only history contract; nothing else is granted.
* ``ix_job_interest_events_worker_time`` — bounded per-worker activation
  counting across an IST business day (daily interest quota).
* ``ix_job_interest_events_job_time`` — bounded per-job occurrence counting
  inside a notification-batch window.
* ``ix_honour_events_reliability_window`` — the rolling 90-day reliability
  scan (``completed_work`` / ``worker_no_show`` occurrences per user+role)
  used by the binding E12 ranking formula. No summary column is introduced:
  the indexed authoritative event query is the single source of truth and is
  documented with EXPLAIN evidence in ``docs/PERFORMANCE.md``.

Availability expiry and the interest notification-batch window carry their
durable generation/deadline provenance in typed scheduled-action payloads
(the established ``JOB_EXPIRE`` pattern), so no availability or batching
columns or tables are added.

Downgrade refuses while any prompt-11 durable activation history would be
discarded instead of silently destroying quota provenance.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e91f4d0a72c3"
down_revision: str | None = "b4d19c73ae62"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INTEREST_EVENTS = "job_interest_events"
WORKER_TIME_INDEX = "ix_job_interest_events_worker_time"
JOB_TIME_INDEX = "ix_job_interest_events_job_time"
RELIABILITY_INDEX = "ix_honour_events_reliability_window"


def upgrade() -> None:
    op.create_table(
        INTEREST_EVENTS,
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("worker_id", sa.Uuid(), nullable=False),
        sa.Column("from_status", sa.String(length=16), nullable=True),
        sa.Column("to_status", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "from_status IS NULL OR from_status IN ('ACTIVE', 'WITHDRAWN', 'REQUESTED')",
            name=op.f("ck_job_interest_events_from_status_valid_or_null"),
        ),
        sa.CheckConstraint(
            "to_status IN ('ACTIVE', 'WITHDRAWN', 'REQUESTED')",
            name=op.f("ck_job_interest_events_to_status_valid"),
        ),
        sa.CheckConstraint(
            "from_status IS DISTINCT FROM to_status",
            name=op.f("ck_job_interest_events_transition_changes_status"),
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name=op.f("fk_job_interest_events_job_id_jobs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id"], ["users.id"],
            name=op.f("fk_job_interest_events_worker_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_interest_events")),
    )
    op.create_index(
        WORKER_TIME_INDEX, INTEREST_EVENTS, ["worker_id", "created_at"], unique=False
    )
    op.create_index(JOB_TIME_INDEX, INTEREST_EVENTS, ["job_id", "created_at"], unique=False)

    op.create_index(
        RELIABILITY_INDEX,
        "honour_events",
        ["user_id", "role", "event_type", "created_at"],
        unique=False,
    )

    # Append-only history: the restricted runtime role gets SELECT, INSERT and
    # nothing else. No existing grant is broadened and the exact ten outbox
    # lifecycle UPDATE columns are untouched.
    op.execute(
        """
        DO $grant$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'mokama_app') THEN
                EXECUTE 'GRANT SELECT, INSERT ON TABLE public.job_interest_events TO mokama_app';
            END IF;
        END
        $grant$;
        """
    )


def downgrade() -> None:
    populated = op.get_bind().execute(
        sa.text("SELECT count(*) FROM public.job_interest_events")
    ).scalar_one()
    if populated:
        raise RuntimeError(
            f"downgrade e91f4d0a72c3 would discard {populated} populated interest "
            "activation-history row(s) that the durable daily quota accounting "
            "depends on. Reconcile that history explicitly before downgrading."
        )
    op.execute(
        """
        DO $revoke$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'mokama_app') THEN
                EXECUTE 'REVOKE SELECT, INSERT ON TABLE public.job_interest_events FROM mokama_app';
            END IF;
        END
        $revoke$;
        """
    )
    op.drop_index(RELIABILITY_INDEX, table_name="honour_events")
    op.drop_index(JOB_TIME_INDEX, table_name=INTEREST_EVENTS)
    op.drop_index(WORKER_TIME_INDEX, table_name=INTEREST_EVENTS)
    op.drop_table(INTEREST_EVENTS)
