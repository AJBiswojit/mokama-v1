"""Prompt 16 hourly work execution: clock-in confirmation actor, no-show
declaration provenance, O3A payable minutes, O7A approved-minute bounds,
O2A structured event evidence, durable additional-hours authorizations and
worker attendance corrections.

Historical rows and earlier migrations are never rewritten. Every column
added to ``hourly_sessions`` is nullable provenance; the two new tables are
Prompt 16-owned ledgers. Downgrade refuses while Prompt 16 facts exist.

O2A: ``hourly_session_events.evidence`` is the strict, allowlisted structured
record for wage-proposal and approval provenance. Authoritative monetary facts
are never encoded only in the free-text ``reason`` string.

Working-hours protection: the runtime role keeps SELECT/INSERT/UPDATE on the
new tables (never DELETE) and the existing SELECT/INSERT-only protection on
``hourly_session_events`` is preserved and re-asserted.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0008_hourly_work_execution"
down_revision: str | None = "0007_work_execution"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # --- hourly_sessions: provenance and bounded wage accounting -----------
    op.add_column(
        "hourly_sessions",
        sa.Column("clock_in_confirmed_by", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "hourly_sessions",
        sa.Column("no_show_declared_at", sa.DateTime(timezone=True), nullable=True),
    )
    # O3A ordinary payable minutes: derived from max(scheduled_start, clock_in)
    # to clock_out, kept separate from the full recorded attendance minutes.
    op.add_column(
        "hourly_sessions",
        sa.Column("payable_minutes", sa.Integer(), nullable=True),
    )
    # O7A: legitimate additional minutes stay independently identifiable and
    # are never folded into (or capped by) the contracted maximum.
    op.add_column(
        "hourly_sessions",
        sa.Column("approved_additional_minutes", sa.Integer(), nullable=True),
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
    op.create_check_constraint(
        "ck_hourly_sessions_worked_requires_clock_out",
        "hourly_sessions",
        "worked_minutes IS NULL OR clock_out_at IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_hourly_sessions_payable_within_worked",
        "hourly_sessions",
        "payable_minutes IS NULL "
        "OR (payable_minutes >= 0 "
        "    AND (worked_minutes IS NULL OR payable_minutes <= worked_minutes))",
    )
    # O7A/O7: ordinary approved base minutes can never exceed the applicable
    # payable minutes and the contracted maximum. Additional legitimate
    # minutes are represented separately and are not capped here.
    op.create_check_constraint(
        "ck_hourly_sessions_approved_within_bounds",
        "hourly_sessions",
        "approved_minutes IS NULL "
        "OR (approved_minutes <= max_minutes "
        "    AND (payable_minutes IS NULL OR approved_minutes <= payable_minutes)"
        "    AND (worked_minutes IS NULL OR approved_minutes <= worked_minutes))",
    )
    op.create_check_constraint(
        "ck_hourly_sessions_approved_additional_nonnegative",
        "hourly_sessions",
        "approved_additional_minutes IS NULL OR approved_additional_minutes >= 0",
    )

    # --- O2A: structured immutable evidence on the append-only event table --
    op.add_column(
        "hourly_session_events",
        sa.Column("evidence", JSONB(), nullable=True),
    )

    # --- O6: durable occurrence-specific additional-hours authorizations ---
    op.create_table(
        "hourly_additional_work_authorizations",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("assignment_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("authorized_minutes", sa.Integer(), nullable=False),
        sa.Column("rate_per_hour_paise", sa.BigInteger(), nullable=False),
        sa.Column(
            "authorized_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("status", sa.String(24), nullable=False, server_default="PENDING_FUNDING"),
        sa.Column("tranche_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["session_id", "assignment_id"],
            ["hourly_sessions.id", "hourly_sessions.assignment_id"],
            name="session_assignment",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "authorized_minutes > 0",
            name="ck_hourly_additional_authorizations_minutes_positive",
        ),
        sa.CheckConstraint(
            "rate_per_hour_paise > 0",
            name="ck_hourly_additional_authorizations_rate_positive",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING_FUNDING', 'FUNDED', 'RELEASED', 'CANCELLED')",
            name="ck_hourly_additional_authorizations_status_valid",
        ),
    )
    op.create_index(
        "ix_hourly_additional_authorizations_session",
        "hourly_additional_work_authorizations",
        ["session_id", "status"],
    )
    op.create_index(
        "ix_hourly_additional_authorizations_assignment",
        "hourly_additional_work_authorizations",
        ["assignment_id"],
    )
    # One authorization owns exactly one top-up occurrence: a second row can
    # never claim the same tranche and double-release its money.
    op.create_index(
        "uq_hourly_additional_authorizations_tranche",
        "hourly_additional_work_authorizations",
        ["tranche_id"],
        unique=True,
        postgresql_where=sa.text("tranche_id IS NOT NULL"),
    )

    # --- O4A: worker-reported attendance corrections (support review) ------
    op.create_table(
        "hourly_attendance_corrections",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("assignment_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column(
            "reported_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("reported_event_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("evidence", JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["session_id", "assignment_id"],
            ["hourly_sessions.id", "hourly_sessions.assignment_id"],
            name="session_assignment",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "kind IN ('CLOCK_IN', 'CLOCK_OUT')",
            name="ck_hourly_attendance_corrections_kind_valid",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'ACCEPTED', 'REJECTED')",
            name="ck_hourly_attendance_corrections_status_valid",
        ),
        sa.CheckConstraint(
            "(status = 'PENDING' AND resolved_at IS NULL) "
            "OR (status <> 'PENDING' AND resolved_at IS NOT NULL)",
            name="ck_hourly_attendance_corrections_resolution_coherent",
        ),
    )
    op.create_index(
        "uq_hourly_attendance_corrections_one_pending",
        "hourly_attendance_corrections",
        ["session_id", "kind"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(
        "ix_hourly_attendance_corrections_assignment",
        "hourly_attendance_corrections",
        ["assignment_id"],
    )

    # --- restricted runtime role -------------------------------------------
    # The two new ledgers are lifecycle records: rows transition in place
    # (PENDING_FUNDING -> FUNDED -> RELEASED, PENDING -> ACCEPTED/REJECTED) but
    # the *terms* the parties agreed are immutable evidence. UPDATE is therefore
    # granted per mutable column instead of table-wide, so the application role
    # can never silently overwrite an authorized minute count, rate snapshot,
    # reporter, reported event time, correction evidence or reason. DELETE is
    # never granted at all.
    op.execute(
        "REVOKE ALL ON TABLE public.hourly_additional_work_authorizations FROM mokama_app"
    )
    op.execute(
        "GRANT SELECT, INSERT ON TABLE public.hourly_additional_work_authorizations "
        "TO mokama_app"
    )
    op.execute(
        "GRANT UPDATE (status, tranche_id, updated_at) "
        "ON TABLE public.hourly_additional_work_authorizations TO mokama_app"
    )
    op.execute("REVOKE ALL ON TABLE public.hourly_attendance_corrections FROM mokama_app")
    op.execute("GRANT SELECT, INSERT ON TABLE public.hourly_attendance_corrections TO mokama_app")
    op.execute(
        "GRANT UPDATE (status, resolved_at, updated_at) "
        "ON TABLE public.hourly_attendance_corrections TO mokama_app"
    )
    # Re-assert the append-only history protection (Prompt 02/0003 contract).
    op.execute("REVOKE ALL ON TABLE public.hourly_session_events FROM mokama_app")
    op.execute("GRANT SELECT, INSERT ON TABLE public.hourly_session_events TO mokama_app")


def downgrade() -> None:
    op.execute("REVOKE ALL ON TABLE public.hourly_attendance_corrections FROM mokama_app")
    op.execute("REVOKE ALL ON TABLE public.hourly_additional_work_authorizations FROM mokama_app")
    bind = op.get_bind()
    has_facts = bind.execute(
        sa.text(
            "SELECT 1 FROM hourly_sessions "
            "WHERE clock_in_confirmed_by IS NOT NULL OR no_show_declared_at IS NOT NULL "
            "   OR payable_minutes IS NOT NULL OR approved_minutes IS NOT NULL "
            "   OR approved_additional_minutes IS NOT NULL "
            "LIMIT 1"
        )
    ).first()
    if has_facts is not None:
        raise RuntimeError(
            "Cannot downgrade 0008_hourly_work_execution while hourly execution "
            "provenance facts exist"
        )
    for table in ("hourly_additional_work_authorizations", "hourly_attendance_corrections"):
        if bind.execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first() is not None:
            raise RuntimeError(f"Cannot downgrade 0008 while {table} rows exist")
    if bind.execute(sa.text("SELECT 1 FROM hourly_session_events LIMIT 1")).first() is not None:
        raise RuntimeError("Cannot downgrade 0008 while hourly session events exist")

    op.drop_index(
        "ix_hourly_attendance_corrections_assignment",
        table_name="hourly_attendance_corrections",
    )
    op.drop_index(
        "uq_hourly_attendance_corrections_one_pending",
        table_name="hourly_attendance_corrections",
    )
    op.drop_table("hourly_attendance_corrections")
    op.drop_index(
        "uq_hourly_additional_authorizations_tranche",
        table_name="hourly_additional_work_authorizations",
    )
    op.drop_index(
        "ix_hourly_additional_authorizations_assignment",
        table_name="hourly_additional_work_authorizations",
    )
    op.drop_index(
        "ix_hourly_additional_authorizations_session",
        table_name="hourly_additional_work_authorizations",
    )
    op.drop_table("hourly_additional_work_authorizations")
    op.drop_column("hourly_session_events", "evidence")
    op.drop_constraint(
        "ck_hourly_sessions_approved_additional_nonnegative", "hourly_sessions", type_="check"
    )
    op.drop_constraint("ck_hourly_sessions_approved_within_bounds", "hourly_sessions", type_="check")
    op.drop_constraint("ck_hourly_sessions_payable_within_worked", "hourly_sessions", type_="check")
    op.drop_constraint(
        "ck_hourly_sessions_worked_requires_clock_out", "hourly_sessions", type_="check"
    )
    op.drop_constraint(
        "ck_hourly_sessions_no_show_declared_coherent", "hourly_sessions", type_="check"
    )
    op.drop_constraint(
        "ck_hourly_sessions_clock_in_confirmed_by_valid", "hourly_sessions", type_="check"
    )
    op.drop_column("hourly_sessions", "approved_additional_minutes")
    op.drop_column("hourly_sessions", "payable_minutes")
    op.drop_column("hourly_sessions", "no_show_declared_at")
    op.drop_column("hourly_sessions", "clock_in_confirmed_by")
