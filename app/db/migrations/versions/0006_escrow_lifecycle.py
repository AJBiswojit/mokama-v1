"""Forward-only Prompt 14 escrow phase identities and immutable retry history.

Historical P13 operations, captures, ledger groups and assignment snapshots are
never rewritten.  The new phase is inferred only for pre-existing ledger rows.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_escrow_lifecycle"
down_revision: str | None = "0005_payment_integrity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("escrow_tranches", sa.Column("occurrence_key", sa.String(160), nullable=True))
    op.create_index(
        "uq_escrow_base_day",
        "escrow_tranches",
        ["assignment_id", "work_day_id", "kind"],
        unique=True,
        postgresql_where=sa.text("kind = 'day'"),
    )
    op.create_index(
        "uq_escrow_base_hourly",
        "escrow_tranches",
        ["assignment_id", "session_id", "kind"],
        unique=True,
        postgresql_where=sa.text("kind = 'hourly'"),
    )
    op.create_index(
        "uq_escrow_occurrence",
        "escrow_tranches",
        ["assignment_id", "occurrence_key"],
        unique=True,
        postgresql_where=sa.text("occurrence_key IS NOT NULL"),
    )
    op.add_column(
        "ledger_groups", sa.Column("phase", sa.String(16), nullable=False, server_default="legacy")
    )
    op.execute(
        "UPDATE ledger_groups SET phase = CASE WHEN reason LIKE '%P2%' THEN 'P2' "
        "WHEN reason LIKE '%P3%' THEN 'P3' WHEN reason LIKE '%P4%' THEN 'P4' "
        "WHEN capture_id IS NOT NULL THEN 'P1' ELSE 'legacy' END"
    )
    op.drop_index("uq_ledger_groups_capture", table_name="ledger_groups")
    op.create_index(
        "uq_ledger_groups_capture",
        "ledger_groups",
        ["capture_id", "phase"],
        unique=True,
        postgresql_where=sa.text("capture_id IS NOT NULL"),
    )
    op.drop_index("uq_ledger_groups_operation", table_name="ledger_groups")
    op.create_index(
        "uq_ledger_groups_operation_phase",
        "ledger_groups",
        ["operation_id", "phase"],
        unique=True,
        postgresql_where=sa.text("operation_id IS NOT NULL"),
    )
    op.create_check_constraint(
        "phase_valid", "ledger_groups", "phase IN ('legacy','P1','P2','P3','P4','P5')"
    )
    op.create_check_constraint(
        "phase_source_valid",
        "ledger_groups",
        "phase = 'legacy' OR (phase IN ('P1','P5') AND capture_id IS NOT NULL) "
        "OR (phase IN ('P2','P3','P4') AND operation_id IS NOT NULL)",
    )
    op.add_column(
        "payment_events",
        sa.Column("fencing_token", sa.Integer(), nullable=False, server_default="0"),
    )
    op.execute("GRANT UPDATE (fencing_token) ON TABLE public.payment_events TO mokama_app")
    op.add_column(
        "admin_action_approvals",
        sa.Column("related_assignment_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_admin_approval_assignment",
        "admin_action_approvals",
        "booking_assignments",
        ["related_assignment_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_admin_approval_assignment", "admin_action_approvals", ["related_assignment_id", "state"]
    )
    op.create_table(
        "payment_provider_attempts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("operation_key", sa.String(255), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(24), nullable=False),
        sa.Column("request", postgresql.JSONB(), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("provider_reference", sa.String(200), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("operation_key", "attempt_no", name="uq_payment_attempt_key"),
        sa.CheckConstraint("attempt_no > 0", name="attempt_positive"),
        sa.CheckConstraint(
            "provider IN ('mock','cashfree','razorpay','external')", name="provider_valid"
        ),
    )
    op.create_index(
        "ix_payment_attempt_reference",
        "payment_provider_attempts",
        ["provider", "provider_reference"],
    )
    op.execute("GRANT SELECT, INSERT ON TABLE public.payment_provider_attempts TO mokama_app")
    op.execute("REVOKE UPDATE, DELETE ON TABLE public.payment_provider_attempts FROM mokama_app")
    op.execute(
        "CREATE FUNCTION public.guard_payment_attempt() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION 'provider attempt history is immutable' USING ERRCODE = '55000'; "
        "END $$"
    )
    op.execute(
        "CREATE TRIGGER trg_payment_attempt_immutable BEFORE UPDATE OR DELETE "
        "ON public.payment_provider_attempts FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_payment_attempt()"
    )


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM payment_provider_attempts)
         OR EXISTS (SELECT 1 FROM escrow_tranches WHERE occurrence_key IS NOT NULL)
         OR EXISTS (SELECT 1 FROM admin_action_approvals WHERE related_assignment_id IS NOT NULL)
         OR EXISTS (SELECT 1 FROM ledger_groups WHERE phase = 'P5')
         OR EXISTS (SELECT operation_id FROM ledger_groups WHERE operation_id IS NOT NULL
                    GROUP BY operation_id HAVING count(*) > 1)
         OR EXISTS (SELECT capture_id FROM ledger_groups WHERE capture_id IS NOT NULL
                    GROUP BY capture_id HAVING count(*) > 1)
         OR EXISTS (SELECT 1 FROM payment_events WHERE fencing_token > 0) THEN
        RAISE EXCEPTION 'downgrade 0006 would discard Prompt 14 financial history';
      END IF;
    END $$""")
    op.execute("DROP TRIGGER trg_payment_attempt_immutable ON public.payment_provider_attempts")
    op.execute("DROP FUNCTION public.guard_payment_attempt()")
    op.drop_table("payment_provider_attempts")
    op.drop_index("ix_admin_approval_assignment", table_name="admin_action_approvals")
    op.drop_constraint("fk_admin_approval_assignment", "admin_action_approvals", type_="foreignkey")
    op.drop_column("admin_action_approvals", "related_assignment_id")
    op.execute("REVOKE UPDATE (fencing_token) ON TABLE public.payment_events FROM mokama_app")
    op.drop_column("payment_events", "fencing_token")
    op.drop_index("uq_ledger_groups_operation_phase", table_name="ledger_groups")
    op.drop_index("uq_ledger_groups_capture", table_name="ledger_groups")
    op.create_index(
        "uq_ledger_groups_capture",
        "ledger_groups",
        ["capture_id"],
        unique=True,
        postgresql_where=sa.text("capture_id IS NOT NULL"),
    )
    op.drop_constraint("phase_source_valid", "ledger_groups", type_="check")
    op.drop_constraint("phase_valid", "ledger_groups", type_="check")
    op.drop_column("ledger_groups", "phase")
    op.create_index(
        "uq_ledger_groups_operation",
        "ledger_groups",
        ["operation_id"],
        unique=True,
        postgresql_where=sa.text("operation_id IS NOT NULL"),
    )
    op.drop_index("uq_escrow_occurrence", table_name="escrow_tranches")
    op.drop_index("uq_escrow_base_hourly", table_name="escrow_tranches")
    op.drop_index("uq_escrow_base_day", table_name="escrow_tranches")
    op.drop_column("escrow_tranches", "occurrence_key")
