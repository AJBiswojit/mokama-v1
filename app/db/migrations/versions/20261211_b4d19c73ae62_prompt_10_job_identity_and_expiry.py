"""Prompt 10: durable job codes, durable transition identity, expiry provenance.

Prompt 10 owns employer job management (create / detail / list / edit / cancel)
and the real ``JOB_EXPIRE`` scheduler handler. It reuses the Prompt 02 ``jobs``
and ``job_status_events`` tables and adds only what the binding contracts
require:

* ``jobs_code_seq`` — the durable ``JOB-YYYY-NNNNNN`` allocator. The sequence is
  global and monotonic; the calendar year comes from Asia/Kolkata at creation
  time and is *not* used to reset the sequence. Values beyond six digits are
  rendered in full (never truncated), and ``jobs.code`` is ``String(32)`` so the
  representation always fits. A rollback may skip values: identifiers are
  unique and monotonic, not gapless.
* ``job_status_events.occurrence_key`` — nullable, durably unique occurrence
  identity for each authorized business transition. HTTP idempotency keys
  expire; this does not.
* ``jobs.last_activity_at`` — authoritative *qualifying* activity provenance
  for the Part E2 "30 days idle" expiry rule. Only substantive authorized
  employer edits refresh it. Creation initializes it; reads, listings,
  scheduler ticks, retries and idempotent replays never do. Legacy rows stay
  NULL (unknown), so no historical activity is fabricated; the expiry rule then
  falls back to ``created_at`` (the only authoritative timestamp that exists),
  which can only make expiry *earlier* than a fabricated refresh would.
* ``ix_jobs_employer_created`` — stable keyset support for ``GET /me/jobs``
  ordered by ``(created_at DESC, id DESC)`` within one employer.
* ``ck_jobs_days_count_matches_span`` — a per-day job's ``days_count`` must
  equal its inclusive work-date span, so the derived counter cannot silently
  drift from the dates it summarizes. The migration verifies existing rows
  first and refuses (naming the offending rows) rather than rewriting them.
* ``USAGE`` on the sequence for the restricted ``mokama_app`` runtime role, and
  nothing else: no table grants change, no append-only protection is relaxed.

Downgrade refuses while any Prompt 10 durable information would be discarded
(generated codes, occurrence keys, activity provenance) instead of destroying
job identity or history.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "b4d19c73ae62"
down_revision: str | None = "a7c3f5e82b41"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None

SEQUENCE = "jobs_code_seq"
#: Passed through the project naming convention (``ck_%(table_name)s_%(constraint_name)s``),
#: so this literal must NOT repeat the ``ck_jobs_`` prefix or PostgreSQL ends up
#: with a double-prefixed, model-mismatched name.
DAYS_CHECK = "days_count_matches_span"
EMPLOYER_INDEX = "ix_jobs_employer_created"
OCCURRENCE_INDEX = "uq_job_status_events_occurrence_key"


def upgrade() -> None:
    # --- durable job-code allocator ---------------------------------------
    # Existing databases may already contain codes (none are produced before
    # Prompt 10, but an operator could have seeded them). The sequence starts
    # after the highest numeric suffix already present so no collision and no
    # historical identity rewrite is possible.
    op.execute(f"CREATE SEQUENCE IF NOT EXISTS public.{SEQUENCE} AS bigint START WITH 1")
    op.execute(
        f"""
        DO $seed$
        DECLARE
            highest bigint;
        BEGIN
            SELECT MAX(NULLIF(regexp_replace(code, '^JOB-[0-9]{{4}}-', ''), '')::bigint)
              INTO highest
              FROM public.jobs
             WHERE code ~ '^JOB-[0-9]{{4}}-[0-9]{{6,}}$';
            IF highest IS NOT NULL THEN
                PERFORM setval('public.{SEQUENCE}', greatest(highest, 1), true);
            END IF;
        END
        $seed$;
        """
    )

    # --- durable transition identity --------------------------------------
    op.add_column(
        "job_status_events", sa.Column("occurrence_key", sa.String(length=200), nullable=True)
    )
    op.create_index(
        OCCURRENCE_INDEX,
        "job_status_events",
        ["occurrence_key"],
        unique=True,
        postgresql_where=sa.text("occurrence_key IS NOT NULL"),
    )

    # --- qualifying activity provenance for the idle-expiry rule ----------
    # Existing rows stay NULL on purpose: the column records *qualifying
    # activity*, and no legacy job has authoritative activity history. The
    # expiry rule treats NULL as "no recorded activity" and falls back to
    # ``created_at``, so uncertainty is preserved instead of invented.
    op.add_column(
        "jobs", sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True)
    )

    # --- stable employer listing keyset ----------------------------------
    op.create_index(
        EMPLOYER_INDEX, "jobs", ["employer_id", "created_at", "id"], unique=False
    )

    # --- per-day days_count consistency ----------------------------------
    incompatible = op.get_bind().execute(
        sa.text(
            "SELECT count(*) FROM public.jobs WHERE job_type = 'per_day' "
            "AND (days_count IS NULL OR days_count <> (end_date - start_date + 1))"
        )
    ).scalar_one()
    if incompatible:
        raise RuntimeError(
            f"{incompatible} per_day job row(s) have days_count inconsistent with their "
            "inclusive work-date span. Prompt 10 will not rewrite historical work terms; "
            "reconcile those rows explicitly before upgrading."
        )
    op.create_check_constraint(
        DAYS_CHECK,
        "jobs",
        "job_type <> 'per_day' OR days_count = (end_date - start_date + 1)",
    )

    # --- narrow runtime grant --------------------------------------------
    op.execute(
        f"""
        DO $grant$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'mokama_app') THEN
                EXECUTE 'GRANT USAGE ON SEQUENCE public.{SEQUENCE} TO mokama_app';
            END IF;
        END
        $grant$;
        """
    )


def downgrade() -> None:
    conn = op.get_bind()
    populated = conn.execute(
        sa.text(
            "SELECT (SELECT count(*) FROM public.jobs WHERE code LIKE 'JOB-%') "
            "+ (SELECT count(*) FROM public.job_status_events "
            "   WHERE occurrence_key IS NOT NULL) "
            "+ (SELECT count(*) FROM public.jobs WHERE last_activity_at IS NOT NULL)"
        )
    ).scalar_one()
    if populated:
        raise RuntimeError(
            "downgrade b4d19c73ae62 would discard populated job codes, durable "
            "transition identity or activity provenance"
        )
    op.execute(
        f"""
        DO $revoke$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'mokama_app') THEN
                EXECUTE 'REVOKE USAGE ON SEQUENCE public.{SEQUENCE} FROM mokama_app';
            END IF;
        END
        $revoke$;
        """
    )
    op.drop_constraint(DAYS_CHECK, "jobs", type_="check")
    op.drop_index(EMPLOYER_INDEX, table_name="jobs")
    op.drop_column("jobs", "last_activity_at")
    op.drop_index(OCCURRENCE_INDEX, table_name="job_status_events")
    op.drop_column("job_status_events", "occurrence_key")
    op.execute(f"DROP SEQUENCE IF EXISTS public.{SEQUENCE}")
