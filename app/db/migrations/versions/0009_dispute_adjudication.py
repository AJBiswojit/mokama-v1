"""Prompt 17 disputes and adjudication: explicit fault provenance, immutable
decision facts, per-tranche allocation provenance, authoritative settlement
timestamps and narrowed runtime privileges.

Historical rows and earlier migrations are never rewritten. Every column
added to ``disputes`` is nullable provenance: pre-Prompt-17 decided rows keep
``fault_finding`` NULL, which means *historically unknown* — never silently
rewritten as an adjudicated no-fault finding (OD-3). ``payment_settled_at``
is backfilled only from authoritative existing confirmation timestamps
(payment operations / confirmed external declarations), never fabricated.

Working-hours protection: the runtime role loses table-level UPDATE/DELETE
on the dispute tables. ``disputes`` keeps only the mutable lifecycle columns;
messages, evidence references and allocations are append-only. Defence in
depth triggers make finalized decision facts immutable even if grants are
ever widened. Downgrade refuses while Prompt 17 adjudication facts exist.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_dispute_adjudication"
down_revision: str | None = "0008_hourly_work_execution"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DISPUTE_UPDATE_COLUMNS = (
    "status",
    "responded_at",
    "overdue_flagged_at",
    "assigned_admin_id",
    "decision",
    "split_worker_pct",
    "neutral_worker_pct",
    "decision_note",
    "evidence_assessment",
    "decided_by",
    "decided_at",
    "fault_finding",
    "fault_attributed_to_user_id",
    "frivolous_flag",
    "settlement_status",
    "pre_dispute_state",
    "resolution_deadline",
    "eligible_adjudicable_paise",
    "worker_allocation_paise",
    "employer_allocation_paise",
    "outstanding_paise",
    "decision_hash",
    "response_due_at",
    "sla_due_at",
    "updated_at",
)

_GUARD_FUNCTION = """
CREATE OR REPLACE FUNCTION public.guard_dispute_immutability()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_TABLE_NAME = 'disputes' THEN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'disputes are never deleted' USING ERRCODE = '55000';
        END IF;
        IF OLD.decided_at IS NOT NULL THEN
            IF NEW.kind IS DISTINCT FROM OLD.kind
               OR NEW.scope_type IS DISTINCT FROM OLD.scope_type
               OR NEW.job_id IS DISTINCT FROM OLD.job_id
               OR NEW.assignment_id IS DISTINCT FROM OLD.assignment_id
               OR NEW.work_day_id IS DISTINCT FROM OLD.work_day_id
               OR NEW.session_id IS DISTINCT FROM OLD.session_id
               OR NEW.raised_by IS DISTINCT FROM OLD.raised_by
               OR NEW.raised_by_role IS DISTINCT FROM OLD.raised_by_role
               OR NEW.against_user_id IS DISTINCT FROM OLD.against_user_id
               OR NEW.category IS DISTINCT FROM OLD.category
               OR NEW.description IS DISTINCT FROM OLD.description
               OR NEW.decision IS DISTINCT FROM OLD.decision
               OR NEW.split_worker_pct IS DISTINCT FROM OLD.split_worker_pct
               OR NEW.neutral_worker_pct IS DISTINCT FROM OLD.neutral_worker_pct
               OR NEW.decision_note IS DISTINCT FROM OLD.decision_note
               OR NEW.evidence_assessment IS DISTINCT FROM OLD.evidence_assessment
               OR NEW.decided_by IS DISTINCT FROM OLD.decided_by
               OR NEW.decided_at IS DISTINCT FROM OLD.decided_at
               OR NEW.fault_finding IS DISTINCT FROM OLD.fault_finding
               OR NEW.fault_attributed_to_user_id IS DISTINCT FROM OLD.fault_attributed_to_user_id
               OR NEW.frivolous_flag IS DISTINCT FROM OLD.frivolous_flag
               OR NEW.eligible_adjudicable_paise IS DISTINCT FROM OLD.eligible_adjudicable_paise
               OR NEW.worker_allocation_paise IS DISTINCT FROM OLD.worker_allocation_paise
               OR NEW.employer_allocation_paise IS DISTINCT FROM OLD.employer_allocation_paise
               OR NEW.outstanding_paise IS DISTINCT FROM OLD.outstanding_paise
               OR NEW.decision_hash IS DISTINCT FROM OLD.decision_hash
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'finalized dispute decision facts are immutable'
                    USING ERRCODE = '55000';
            END IF;
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '% rows are append-only', TG_TABLE_NAME USING ERRCODE = '55000';
END
$guard$;
"""


def upgrade() -> None:
    # --- disputes: adjudication provenance (all nullable, historical-safe) --
    op.add_column("disputes", sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("disputes", sa.Column("fault_finding", sa.String(length=16), nullable=True))
    op.add_column("disputes", sa.Column("fault_attributed_to_user_id", sa.Uuid(), nullable=True))
    op.add_column("disputes", sa.Column("evidence_assessment", sa.Text(), nullable=True))
    op.add_column("disputes", sa.Column("neutral_worker_pct", sa.SmallInteger(), nullable=True))
    op.add_column("disputes", sa.Column("decision_hash", sa.String(length=64), nullable=True))
    op.add_column(
        "disputes", sa.Column("eligible_adjudicable_paise", sa.BigInteger(), nullable=True)
    )
    op.add_column("disputes", sa.Column("worker_allocation_paise", sa.BigInteger(), nullable=True))
    op.add_column(
        "disputes", sa.Column("employer_allocation_paise", sa.BigInteger(), nullable=True)
    )
    op.add_column("disputes", sa.Column("outstanding_paise", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        "disputes_fault_attributed_to_user_id_fkey",
        "disputes",
        "users",
        ["fault_attributed_to_user_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "fault_finding_valid",
        "disputes",
        "fault_finding IS NULL OR fault_finding IN ('fault', 'no_fault')",
    )
    op.create_check_constraint(
        "fault_coherence",
        "disputes",
        "(fault_attributed_to_user_id IS NULL OR fault_finding = 'fault') AND "
        "(fault_finding IS DISTINCT FROM 'fault' OR fault_attributed_to_user_id IS NOT NULL) AND "
        "(fault_finding IS DISTINCT FROM 'no_fault' OR fault_attributed_to_user_id IS NULL)",
    )
    op.create_check_constraint(
        "fault_attributed_to_party",
        "disputes",
        "fault_attributed_to_user_id IS NULL "
        "OR fault_attributed_to_user_id IN (raised_by, against_user_id)",
    )
    op.create_check_constraint(
        "neutral_never_attributes_fault",
        "disputes",
        "decision IS DISTINCT FROM 'NEUTRAL' OR fault_attributed_to_user_id IS NULL",
    )
    op.create_check_constraint(
        "neutral_pct_range",
        "disputes",
        "neutral_worker_pct IS NULL OR neutral_worker_pct BETWEEN 0 AND 100",
    )
    op.create_check_constraint(
        "neutral_pct_matches_decision",
        "disputes",
        "neutral_worker_pct IS NULL OR decision = 'NEUTRAL'",
    )
    op.create_check_constraint(
        "decision_amounts_nonnegative",
        "disputes",
        "(eligible_adjudicable_paise IS NULL OR eligible_adjudicable_paise >= 0) AND "
        "(worker_allocation_paise IS NULL OR worker_allocation_paise >= 0) AND "
        "(employer_allocation_paise IS NULL OR employer_allocation_paise >= 0) AND "
        "(outstanding_paise IS NULL OR outstanding_paise >= 0)",
    )

    # --- dispute_allocations: immutable per-tranche provenance --------------
    op.create_table(
        "dispute_allocations",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("dispute_id", sa.Uuid(), nullable=False),
        sa.Column("tranche_id", sa.Uuid(), nullable=True),
        sa.Column("external_record_id", sa.Uuid(), nullable=True),
        sa.Column("basis", sa.String(length=16), nullable=False),
        sa.Column("gross_entitlement_paise", sa.BigInteger(), nullable=False),
        sa.Column("captured_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("confirmed_worker_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("committed_worker_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("confirmed_employer_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("committed_employer_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("available_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("protected_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("eligible_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("worker_new_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("employer_refund_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("outstanding_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("basis IN ('ESCROW', 'RECORD_ONLY')", name="basis_valid"),
        sa.CheckConstraint(
            "(basis = 'ESCROW' AND tranche_id IS NOT NULL AND external_record_id IS NULL) OR "
            "(basis = 'RECORD_ONLY' AND tranche_id IS NULL)",
            name="basis_matches_target",
        ),
        sa.CheckConstraint(
            "gross_entitlement_paise >= 0 AND captured_paise >= 0 "
            "AND confirmed_worker_paise >= 0 AND committed_worker_paise >= 0 "
            "AND confirmed_employer_paise >= 0 AND committed_employer_paise >= 0 "
            "AND available_paise >= 0 AND protected_paise >= 0 AND eligible_paise >= 0 "
            "AND worker_new_paise >= 0 AND employer_refund_paise >= 0 "
            "AND outstanding_paise >= 0",
            name="amounts_nonnegative",
        ),
        sa.CheckConstraint(
            "worker_new_paise + employer_refund_paise = protected_paise + eligible_paise",
            name="allocation_conserves",
        ),
        sa.CheckConstraint(
            "protected_paise + eligible_paise <= available_paise OR basis = 'RECORD_ONLY'",
            name="allocation_within_available",
        ),
        sa.ForeignKeyConstraint(
            ["dispute_id"], ["disputes.id"], name="dispute_allocations_dispute", ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["tranche_id"],
            ["escrow_tranches.id"],
            name="dispute_allocations_tranche",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["external_record_id"],
            ["external_payment_records.id"],
            name="dispute_allocations_record",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_dispute_allocations_tranche",
        "dispute_allocations",
        ["dispute_id", "tranche_id"],
        unique=True,
        postgresql_where=sa.text("tranche_id IS NOT NULL"),
    )
    op.create_index(
        "uq_dispute_allocations_record_only",
        "dispute_allocations",
        ["dispute_id", "external_record_id"],
        unique=True,
        postgresql_where=sa.text("basis = 'RECORD_ONLY' AND external_record_id IS NOT NULL"),
    )
    op.create_index(
        "ix_dispute_allocations_dispute", "dispute_allocations", ["dispute_id"], unique=False
    )
    op.create_index(
        "ix_dispute_allocations_tranche", "dispute_allocations", ["tranche_id"], unique=False
    )

    # --- authoritative settlement timestamps (complaint window anchor) -----
    op.add_column(
        "work_days", sa.Column("payment_settled_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "hourly_sessions",
        sa.Column("payment_settled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        """
        UPDATE public.work_days AS w
        SET payment_settled_at = sub.ts
        FROM (
            SELECT t.work_day_id AS unit_id, MAX(o.confirmed_at) AS ts
            FROM public.payment_operations AS o
            JOIN public.escrow_tranches AS t ON t.id = o.tranche_id
            WHERE o.status = 'CONFIRMED' AND t.work_day_id IS NOT NULL
              AND o.confirmed_at IS NOT NULL
            GROUP BY t.work_day_id
        ) AS sub
        WHERE w.id = sub.unit_id AND w.payment_state = 'SETTLED' AND sub.ts IS NOT NULL
        """
    )
    op.execute(
        """
        UPDATE public.hourly_sessions AS s
        SET payment_settled_at = sub.ts
        FROM (
            SELECT t.session_id AS unit_id, MAX(o.confirmed_at) AS ts
            FROM public.payment_operations AS o
            JOIN public.escrow_tranches AS t ON t.id = o.tranche_id
            WHERE o.status = 'CONFIRMED' AND t.session_id IS NOT NULL
              AND o.confirmed_at IS NOT NULL
            GROUP BY t.session_id
        ) AS sub
        WHERE s.id = sub.unit_id AND s.payment_state = 'SETTLED' AND sub.ts IS NOT NULL
        """
    )
    op.execute(
        """
        UPDATE public.work_days AS w
        SET payment_settled_at = sub.ts
        FROM (
            SELECT r.work_day_id AS unit_id, MAX(d.responded_at) AS ts
            FROM public.external_payment_records AS r
            JOIN public.external_payment_declarations AS d
              ON d.record_id = r.id AND d.status = 'CONFIRMED'
            WHERE r.work_day_id IS NOT NULL AND d.responded_at IS NOT NULL
            GROUP BY r.work_day_id
        ) AS sub
        WHERE w.id = sub.unit_id AND w.payment_state = 'SETTLED'
          AND w.payment_settled_at IS NULL AND sub.ts IS NOT NULL
        """
    )
    op.execute(
        """
        UPDATE public.hourly_sessions AS s
        SET payment_settled_at = sub.ts
        FROM (
            SELECT r.session_id AS unit_id, MAX(d.responded_at) AS ts
            FROM public.external_payment_records AS r
            JOIN public.external_payment_declarations AS d
              ON d.record_id = r.id AND d.status = 'CONFIRMED'
            WHERE r.session_id IS NOT NULL AND d.responded_at IS NOT NULL
            GROUP BY r.session_id
        ) AS sub
        WHERE s.id = sub.unit_id AND s.payment_state = 'SETTLED'
          AND s.payment_settled_at IS NULL AND sub.ts IS NOT NULL
        """
    )

    # --- immutability guards + narrowed runtime privileges ------------------
    op.execute(_GUARD_FUNCTION)
    op.execute(
        "CREATE TRIGGER guard_disputes_immutable BEFORE UPDATE OR DELETE ON public.disputes "
        "FOR EACH ROW EXECUTE FUNCTION public.guard_dispute_immutability()"
    )
    for table in ("dispute_messages", "dispute_evidence", "dispute_allocations"):
        op.execute(
            f"CREATE TRIGGER guard_{table}_immutable BEFORE UPDATE OR DELETE ON public.{table} "
            "FOR EACH ROW EXECUTE FUNCTION public.guard_dispute_immutability()"
        )
    op.execute("REVOKE UPDATE, DELETE ON TABLE public.disputes FROM mokama_app")
    names = ", ".join(_DISPUTE_UPDATE_COLUMNS)
    op.execute(f"GRANT UPDATE ({names}) ON TABLE public.disputes TO mokama_app")
    for table in ("dispute_messages", "dispute_evidence"):
        op.execute(f"REVOKE UPDATE, DELETE ON TABLE public.{table} FROM mokama_app")
    op.execute("REVOKE UPDATE, DELETE ON TABLE public.dispute_allocations FROM mokama_app")
    op.execute("GRANT SELECT, INSERT ON TABLE public.dispute_allocations TO mokama_app")
    op.execute("GRANT UPDATE (payment_settled_at) ON TABLE public.work_days TO mokama_app")
    op.execute("GRANT UPDATE (payment_settled_at) ON TABLE public.hourly_sessions TO mokama_app")

    # --- RECORD_ONLY adjudication waiver accounting -------------------------
    # ``agreed_due_paise`` is DB-immutable (0005 identity guard) and the
    # totals equality must keep holding, so a valid decision's employer
    # waiver is a third component: confirmed + balance + waived = agreed.
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "ADD COLUMN waived_paise BIGINT NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "DROP CONSTRAINT ck_external_payment_records_totals_nonnegative"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "ADD CONSTRAINT ck_external_payment_records_totals_nonnegative "
        "CHECK (confirmed_total_paise >= 0 AND balance_paise >= 0 AND waived_paise >= 0)"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "DROP CONSTRAINT ck_external_payment_records_due_is_confirmed_plus_balance"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "ADD CONSTRAINT ck_external_payment_records_due_is_confirmed_balance_waived "
        "CHECK (confirmed_total_paise + balance_paise + waived_paise = agreed_due_paise)"
    )
    op.execute("GRANT UPDATE (waived_paise) ON TABLE public.external_payment_records TO mokama_app")

    # --- Cancellation-guarantee supplements --------------------------------
    # ``agreed_due_paise`` is immutable (0005 identity guard), so when the
    # D-16-O employer-cancellation guarantee exceeds the established primary
    # obligation, the excess is a distinct supplemental obligation row keyed
    # by its cancellation occurrence — never a rewrite of the primary and
    # never silently discarded. Exactly one primary row per work unit is
    # preserved with partial unique indexes.
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "ADD COLUMN kind VARCHAR(24) NOT NULL DEFAULT 'primary'"
    )
    op.execute("ALTER TABLE public.external_payment_records ADD COLUMN occurrence_key VARCHAR(128)")
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "ADD CONSTRAINT ck_external_payment_records_kind_valid "
        "CHECK (kind IN ('primary', 'cancellation_supplement'))"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "ADD CONSTRAINT ck_external_payment_records_kind_occurrence_coherent "
        "CHECK ((kind = 'primary' AND occurrence_key IS NULL) "
        "OR (kind = 'cancellation_supplement' AND occurrence_key IS NOT NULL))"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "DROP CONSTRAINT uq_external_payment_records_work_day_id"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "DROP CONSTRAINT uq_external_payment_records_session_id"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_epr_primary_work_day "
        "ON public.external_payment_records (work_day_id) WHERE kind = 'primary'"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_epr_primary_session "
        "ON public.external_payment_records (session_id) WHERE kind = 'primary'"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_epr_occurrence_key "
        "ON public.external_payment_records (occurrence_key) "
        "WHERE occurrence_key IS NOT NULL"
    )


def downgrade() -> None:
    op.execute(
        """
        DO $guard$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.dispute_allocations)
               OR EXISTS (SELECT 1 FROM public.disputes WHERE decision_hash IS NOT NULL)
               OR EXISTS (SELECT 1 FROM public.external_payment_records WHERE waived_paise > 0)
               OR EXISTS (SELECT 1 FROM public.external_payment_records WHERE kind <> 'primary') THEN
                RAISE EXCEPTION 'refusing to remove dispute adjudication protections'
                    USING DETAIL = 'prompt 17 adjudication facts are populated';
            END IF;
        END
        $guard$
        """
    )
    for table in ("dispute_allocations", "dispute_evidence", "dispute_messages", "disputes"):
        op.execute(f"DROP TRIGGER IF EXISTS guard_{table}_immutable ON public.{table}")
    op.execute("DROP FUNCTION IF EXISTS public.guard_dispute_immutability()")
    op.drop_index("ix_dispute_allocations_tranche", table_name="dispute_allocations")
    op.drop_index("ix_dispute_allocations_dispute", table_name="dispute_allocations")
    op.drop_index("uq_dispute_allocations_record_only", table_name="dispute_allocations")
    op.drop_index("uq_dispute_allocations_tranche", table_name="dispute_allocations")
    op.drop_table("dispute_allocations")
    op.drop_constraint("decision_amounts_nonnegative", "disputes", type_="check")
    op.drop_constraint("neutral_pct_matches_decision", "disputes", type_="check")
    op.drop_constraint("neutral_pct_range", "disputes", type_="check")
    op.drop_constraint("neutral_never_attributes_fault", "disputes", type_="check")
    op.drop_constraint("fault_attributed_to_party", "disputes", type_="check")
    op.drop_constraint("fault_coherence", "disputes", type_="check")
    op.drop_constraint("fault_finding_valid", "disputes", type_="check")
    op.drop_constraint("disputes_fault_attributed_to_user_id_fkey", "disputes", type_="foreignkey")
    op.drop_column("disputes", "outstanding_paise")
    op.drop_column("disputes", "employer_allocation_paise")
    op.drop_column("disputes", "worker_allocation_paise")
    op.drop_column("disputes", "eligible_adjudicable_paise")
    op.drop_column("disputes", "decision_hash")
    op.drop_column("disputes", "neutral_worker_pct")
    op.drop_column("disputes", "evidence_assessment")
    op.drop_column("disputes", "fault_attributed_to_user_id")
    op.drop_column("disputes", "fault_finding")
    op.drop_column("disputes", "responded_at")
    op.drop_column("hourly_sessions", "payment_settled_at")
    op.drop_column("work_days", "payment_settled_at")
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "DROP CONSTRAINT ck_external_payment_records_due_is_confirmed_balance_waived"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "ADD CONSTRAINT ck_external_payment_records_due_is_confirmed_plus_balance "
        "CHECK (confirmed_total_paise + balance_paise = agreed_due_paise)"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "DROP CONSTRAINT ck_external_payment_records_totals_nonnegative"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "ADD CONSTRAINT ck_external_payment_records_totals_nonnegative "
        "CHECK (confirmed_total_paise >= 0 AND balance_paise >= 0)"
    )
    op.execute("ALTER TABLE public.external_payment_records DROP COLUMN waived_paise")
    op.execute("DROP INDEX IF EXISTS public.uq_epr_primary_work_day")
    op.execute("DROP INDEX IF EXISTS public.uq_epr_primary_session")
    op.execute("DROP INDEX IF EXISTS public.uq_epr_occurrence_key")
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "DROP CONSTRAINT ck_external_payment_records_kind_occurrence_coherent"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "DROP CONSTRAINT ck_external_payment_records_kind_valid"
    )
    op.execute("ALTER TABLE public.external_payment_records DROP COLUMN occurrence_key")
    op.execute("ALTER TABLE public.external_payment_records DROP COLUMN kind")
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "ADD CONSTRAINT uq_external_payment_records_work_day_id UNIQUE (work_day_id)"
    )
    op.execute(
        "ALTER TABLE public.external_payment_records "
        "ADD CONSTRAINT uq_external_payment_records_session_id UNIQUE (session_id)"
    )
    op.execute("GRANT UPDATE, DELETE ON TABLE public.disputes TO mokama_app")
    op.execute("GRANT UPDATE, DELETE ON TABLE public.dispute_messages TO mokama_app")
    op.execute("GRANT UPDATE, DELETE ON TABLE public.dispute_evidence TO mokama_app")
