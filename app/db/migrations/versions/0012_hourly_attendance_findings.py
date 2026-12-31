"""Attendance adjudication for hourly employer cancellations (owner-approved design).

Adds one durable, append-only attendance determination per hourly session. A qualifying
determination establishes trusted arrival for the D-16-O 50% post-arrival guarantee. It is
never a clock-in, never a wage, and never a settlement by itself.

Each finding is bound to its exact session, assignment, optional dispute and the
``admin_action_approvals`` row that proposed and checked it (maker, independent super-admin
checker, TOTP-verified execution). The approval row is reused from the existing maker/checker
foundation, so pending, rejected and expired proposals never block a fresh proposal: only an
executed finding occupies the single slot for its session.

Runtime privileges: ``mokama_app`` may SELECT and INSERT only. Finalized rows are guarded by a
trigger refusing UPDATE and DELETE. Downgrade refuses while any finding exists, so adjudicated
attendance is never silently discarded.

Single linear head on top of ``0011_safety_report_urgency``. No merged migration is modified.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012_hourly_attendance_findings"
down_revision: str | None = "0011_safety_report_urgency"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GUARD = """
CREATE OR REPLACE FUNCTION public.guard_attendance_finding_immutability()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    RAISE EXCEPTION 'hourly attendance findings are append-only' USING ERRCODE = '55000';
END
$guard$
"""


_PROVENANCE = """
CREATE OR REPLACE FUNCTION public.guard_attendance_finding_provenance()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
DECLARE
    a RECORD;
    checker_is_super BOOLEAN;
BEGIN
    SELECT state, operation_type, target_type, target_id, maker_admin_id,
           checker_admin_id, related_assignment_id, approved_payload
      INTO a
      FROM public.admin_action_approvals
     WHERE id = NEW.approval_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'attendance finding requires an approval'
            USING ERRCODE = '23514', CONSTRAINT = 'finding_requires_approval';
    END IF;
    SELECT EXISTS (
        SELECT 1 FROM public.admin_users u
         WHERE u.id = NEW.checker_admin_id AND u.role = 'super_admin' AND u.status = 'active'
    ) INTO checker_is_super;
    IF a.state IS DISTINCT FROM 'executed'
       OR a.operation_type IS DISTINCT FROM 'hourly_attendance_finding'
       OR a.target_type IS DISTINCT FROM 'hourly_session'
       OR a.target_id IS DISTINCT FROM NEW.session_id
       OR a.related_assignment_id IS DISTINCT FROM NEW.assignment_id
       OR a.maker_admin_id IS DISTINCT FROM NEW.maker_admin_id
       OR a.checker_admin_id IS DISTINCT FROM NEW.checker_admin_id
       OR NEW.maker_admin_id = NEW.checker_admin_id
       OR NOT checker_is_super
       -- The finding must be exactly the approved material determination: an executed approval
       -- for one determination (or other material facts) cannot authorize a different one.
       OR NEW.determination IS DISTINCT FROM a.approved_payload->>'determination'
       OR NEW.qualifying_arrival_at
              IS DISTINCT FROM (a.approved_payload->>'qualifying_arrival_at')::timestamptz
       OR NEW.dispute_id IS DISTINCT FROM (a.approved_payload->>'dispute_id')::uuid
       OR NEW.evidence_digest IS DISTINCT FROM a.approved_payload->>'evidence_digest'
       OR NEW.material_digest IS DISTINCT FROM a.approved_payload->>'material_digest'
    THEN
        RAISE EXCEPTION 'attendance finding provenance is not an executed independent approval'
            USING ERRCODE = '23514', CONSTRAINT = 'finding_provenance';
    END IF;
    RETURN NEW;
END
$guard$
"""


def upgrade() -> None:
    op.create_table(
        "hourly_attendance_findings",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("assignment_id", sa.Uuid(), nullable=False),
        sa.Column("dispute_id", sa.Uuid(), nullable=True),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("determination", sa.String(length=32), nullable=False),
        sa.Column("qualifying_arrival_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "evidence_refs",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("evidence_digest", sa.String(length=64), nullable=False),
        sa.Column("material_digest", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("policy_provenance", postgresql.JSONB(), nullable=False),
        sa.Column("money_effect", sa.String(length=40), nullable=False),
        sa.Column("maker_admin_id", sa.Uuid(), nullable=False),
        sa.Column("checker_admin_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_hourly_attendance_findings"),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["hourly_sessions.id"],
            name="hourly_attendance_findings_session",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["assignment_id"],
            ["booking_assignments.id"],
            name="hourly_attendance_findings_assignment",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["dispute_id"],
            ["disputes.id"],
            name="hourly_attendance_findings_dispute",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["approval_id"],
            ["admin_action_approvals.id"],
            name="hourly_attendance_findings_approval",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["maker_admin_id"],
            ["admin_users.id"],
            name="hourly_attendance_findings_maker",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["checker_admin_id"],
            ["admin_users.id"],
            name="hourly_attendance_findings_checker",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("session_id", name="uq_hourly_attendance_findings_session"),
        sa.UniqueConstraint("approval_id", name="uq_hourly_attendance_findings_approval"),
        sa.UniqueConstraint("idempotency_key", name="uq_hourly_attendance_findings_idem"),
        sa.CheckConstraint(
            "determination IN ('QUALIFYING_ARRIVAL', 'NOT_ESTABLISHED')",
            name="determination_valid",
        ),
        sa.CheckConstraint(
            "(determination = 'QUALIFYING_ARRIVAL') = (qualifying_arrival_at IS NOT NULL)",
            name="arrival_matches_determination",
        ),
        sa.CheckConstraint(
            "money_effect IN ('none_negative', 'none_not_cancelled', 'held_protected_floor', "
            "'record_only_topup', 'none_settled_review')",
            name="money_effect_valid",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_refs) = 'array' AND jsonb_array_length(evidence_refs) >= 1",
            name="evidence_refs_present",
        ),
        sa.CheckConstraint("length(btrim(reason)) BETWEEN 1 AND 2000", name="reason_bounded"),
        sa.CheckConstraint("maker_admin_id <> checker_admin_id", name="maker_not_checker"),
        sa.CheckConstraint(
            "executed_at >= decided_at",
            name="decision_order",
        ),
    )
    op.create_index(
        "ix_hourly_attendance_findings_assignment",
        "hourly_attendance_findings",
        ["assignment_id"],
        unique=False,
    )
    op.execute(
        "COMMENT ON TABLE public.hourly_attendance_findings IS "
        "'Append-only adjudicated attendance for hourly sessions. "
        "Not a clock-in, wage or settlement.'"
    )

    op.execute(_GUARD)
    op.execute(_PROVENANCE)
    op.execute(
        "CREATE TRIGGER guard_hourly_attendance_findings_provenance "
        "BEFORE INSERT ON public.hourly_attendance_findings "
        "FOR EACH ROW EXECUTE FUNCTION public.guard_attendance_finding_provenance()"
    )
    op.execute(
        "CREATE TRIGGER guard_hourly_attendance_findings_immutable "
        "BEFORE UPDATE OR DELETE ON public.hourly_attendance_findings "
        "FOR EACH ROW EXECUTE FUNCTION public.guard_attendance_finding_immutability()"
    )
    op.execute("REVOKE UPDATE, DELETE ON TABLE public.hourly_attendance_findings FROM mokama_app")
    op.execute("GRANT SELECT, INSERT ON TABLE public.hourly_attendance_findings TO mokama_app")


def downgrade() -> None:
    op.execute(
        """
        DO $guard$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.hourly_attendance_findings) THEN
                RAISE EXCEPTION 'refusing to discard adjudicated attendance'
                    USING DETAIL = 'hourly_attendance_findings is populated';
            END IF;
        END
        $guard$
        """
    )
    op.execute(
        "DROP TRIGGER IF EXISTS guard_hourly_attendance_findings_immutable "
        "ON public.hourly_attendance_findings"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS guard_hourly_attendance_findings_provenance "
        "ON public.hourly_attendance_findings"
    )
    op.execute("DROP FUNCTION IF EXISTS public.guard_attendance_finding_provenance()")
    op.execute("DROP FUNCTION IF EXISTS public.guard_attendance_finding_immutability()")
    op.drop_index(
        "ix_hourly_attendance_findings_assignment", table_name="hourly_attendance_findings"
    )
    op.drop_table("hourly_attendance_findings")
