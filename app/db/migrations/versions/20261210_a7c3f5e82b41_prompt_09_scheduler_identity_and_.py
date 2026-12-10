"""Prompt 09: scheduler durable identity, outcome/cancellation metadata, outbox runtime grant.

The scheduler reuses the existing ``scheduled_actions`` table (Part D7/M8). This
migration adds only what the binding Prompt 09 contracts require:

* ``logical_key`` — durable unique logical action identity covering **all**
  lifecycle states, so a replayed schedule after completion, cancellation or
  terminal failure cannot recreate work (Part M8 recurring occurrence keys).
* ``generation`` — the authorized supersession generation of an action.
* ``original_run_at`` — immutable business-deadline provenance; retry backoff
  moves ``run_at`` but never rewrites the original deadline.
* ``result`` / ``error_class`` — bounded outcome metadata and the mandatory
  terminal failure classification (E11 step 4).
* ``cancelled_at`` / ``cancel_reason`` / ``superseded_by`` — cancellation and
  supersession fields with state-coherence constraints.
* a narrow column-level ``UPDATE`` grant on ``outbox_events`` operational
  fields for the restricted ``mokama_app`` runtime role. The Prompt 07 outbox
  publisher updates claim/lease/retry state but migration 0003 classified
  ``outbox_events`` as append-only, so runtime ``UPDATE`` was denied (verified
  live: "permission denied for table outbox_events"). Event identity, type,
  business aggregate and payload remain immutable to the runtime role, and the
  role gains no DELETE or TRUNCATE.

Existing rows (if any) receive the documented non-conflicting legacy identity
``legacy:<row id>``; no historical logical occurrence is invented. The
downgrade refuses while outcome, cancellation, supersession or non-legacy
identity information is populated, instead of discarding it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a7c3f5e82b41"
down_revision: str | None = "e4a17c92d5b8"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None


def _backfill_identity() -> None:
    op.execute(
        "UPDATE public.scheduled_actions SET logical_key = 'legacy:' || id "
        "WHERE logical_key IS NULL"
    )
    op.execute(
        "UPDATE public.scheduled_actions SET original_run_at = run_at "
        "WHERE original_run_at IS NULL"
    )


def upgrade() -> None:
    # --- scheduled_actions: durable identity and outcome/cancellation metadata
    op.add_column(
        "scheduled_actions", sa.Column("logical_key", sa.String(length=200), nullable=True)
    )
    op.add_column(
        "scheduled_actions",
        sa.Column("generation", sa.SmallInteger(), server_default="1", nullable=False),
    )
    op.add_column(
        "scheduled_actions",
        sa.Column("original_run_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "scheduled_actions",
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "scheduled_actions",
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "scheduled_actions", sa.Column("cancel_reason", sa.String(length=200), nullable=True)
    )
    op.add_column("scheduled_actions", sa.Column("superseded_by", sa.Uuid(), nullable=True))
    op.add_column(
        "scheduled_actions", sa.Column("error_class", sa.String(length=32), nullable=True)
    )
    _backfill_identity()
    op.alter_column("scheduled_actions", "logical_key", nullable=False)
    op.alter_column("scheduled_actions", "original_run_at", nullable=False)

    op.create_unique_constraint(
        "uq_scheduled_actions_logical_key", "scheduled_actions", ["logical_key"]
    )
    op.create_check_constraint("generation_positive", "scheduled_actions", "generation >= 1")
    op.create_check_constraint(
        "superseded_not_self", "scheduled_actions", "superseded_by <> id"
    )
    op.create_check_constraint(
        "cancelled_state_coherent",
        "scheduled_actions",
        "(status = 'cancelled') = (cancelled_at IS NOT NULL)",
    )
    op.create_check_constraint(
        "failed_has_error_class",
        "scheduled_actions",
        "status <> 'failed' OR error_class IS NOT NULL",
    )
    op.create_check_constraint(
        "done_has_completed_at",
        "scheduled_actions",
        "status <> 'done' OR completed_at IS NOT NULL",
    )
    op.create_check_constraint(
        "error_class_valid",
        "scheduled_actions",
        "error_class IS NULL OR error_class IN "
        "('invalid_payload', 'unsupported_handler', 'definitive_rejection', "
        "'uncertain_external', 'exhausted')",
    )
    op.create_foreign_key(
        "fk_scheduled_actions_superseded_by",
        "scheduled_actions",
        "scheduled_actions",
        ["superseded_by"],
        ["id"],
        ondelete="RESTRICT",
    )

    # --- otp_events: the J4 30-day retention purge filters on created_at only
    op.create_index("ix_otp_events_created_at", "otp_events", ["created_at"])

    # --- outbox_events: narrow operational UPDATE grant for mokama_app
    op.execute(
        """
        DO $grant$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'mokama_app') THEN
                EXECUTE 'GRANT UPDATE (status, published_at, attempts, next_attempt_at, '
                    || 'lease_token, lease_expires_at, fencing_token, claimed_at, '
                    || 'last_attempt_at, last_error) '
                    || 'ON TABLE public.outbox_events TO mokama_app';
            END IF;
        END
        $grant$;
        """
    )


def downgrade() -> None:
    conn = op.get_bind()
    guarded = conn.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM public.scheduled_actions WHERE "
            "result IS NOT NULL OR cancelled_at IS NOT NULL OR superseded_by IS NOT NULL "
            "OR error_class IS NOT NULL OR logical_key NOT LIKE 'legacy:%')"
        )
    ).scalar()
    if guarded:
        raise RuntimeError(
            "downgrade a7c3f5e82b41 would discard populated scheduler identity, "
            "outcome or supersession information"
        )
    op.execute(
        """
        DO $revoke$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'mokama_app') THEN
                EXECUTE 'REVOKE UPDATE ON TABLE public.outbox_events FROM mokama_app';
            END IF;
        END
        $revoke$;
        """
    )
    op.drop_index("ix_otp_events_created_at", table_name="otp_events")
    op.drop_constraint(
        "fk_scheduled_actions_superseded_by", "scheduled_actions", type_="foreignkey"
    )
    for name in (
        "error_class_valid",
        "done_has_completed_at",
        "failed_has_error_class",
        "cancelled_state_coherent",
        "superseded_not_self",
        "generation_positive",
    ):
        op.drop_constraint(name, "scheduled_actions", type_="check")
    op.drop_constraint(
        "uq_scheduled_actions_logical_key", "scheduled_actions", type_="unique"
    )
    for column in (
        "error_class",
        "superseded_by",
        "cancel_reason",
        "cancelled_at",
        "result",
        "original_run_at",
        "generation",
        "logical_key",
    ):
        op.drop_column("scheduled_actions", column)
