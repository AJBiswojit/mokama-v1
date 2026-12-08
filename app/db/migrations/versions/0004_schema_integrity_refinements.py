"""Use stored employment time zones and freeze agreed terms in history rows.

Revision ID: 0004_schema_integrity
Revises: 0003_runtime_permissions

This forward-only refinement leaves the published schema revision and the
permission/ledger migration unchanged. Database trigger bodies are frozen here.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004_schema_integrity"
down_revision: str | None = "0003_runtime_permissions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Allow persisted job time zones and make accepted financial terms durable."""
    op.drop_constraint(op.f("ck_jobs_launch_timezone"), "jobs", type_="check")
    op.execute(
        """
        CREATE FUNCTION public.guard_booking_assignment_terms()
        RETURNS trigger LANGUAGE plpgsql AS $assignment$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'booking assignments are permanent employment history'
                    USING ERRCODE = '55000';
            END IF;
            IF ROW(OLD.job_id, OLD.employer_id, OLD.worker_id, OLD.payment_mode, OLD.provider,
                   OLD.terms_snapshot, OLD.provider_snapshot, OLD.snapshot_version,
                   OLD.accepted_at, OLD.booking_deadline)
               IS DISTINCT FROM
               ROW(NEW.job_id, NEW.employer_id, NEW.worker_id, NEW.payment_mode, NEW.provider,
                   NEW.terms_snapshot, NEW.provider_snapshot, NEW.snapshot_version,
                   NEW.accepted_at, NEW.booking_deadline) THEN
                RAISE EXCEPTION 'accepted booking terms, parties and payment mode are immutable'
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END
        $assignment$;
        """
    )
    op.execute(
        "CREATE TRIGGER trg_booking_assignment_terms_immutable "
        "BEFORE UPDATE OR DELETE ON public.booking_assignments FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_booking_assignment_terms()"
    )
    op.execute(
        """
        CREATE FUNCTION public.guard_escrow_tranche_terms()
        RETURNS trigger LANGUAGE plpgsql AS $tranche$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'escrow tranche records cannot be deleted' USING ERRCODE = '55000';
            END IF;
            IF ROW(OLD.assignment_id, OLD.payment_mode, OLD.work_day_id, OLD.session_id,
                   OLD.kind, OLD.amount_paise, OLD.platform_fee_paise, OLD.gateway_fee_paise)
               IS DISTINCT FROM
               ROW(NEW.assignment_id, NEW.payment_mode, NEW.work_day_id, NEW.session_id,
                   NEW.kind, NEW.amount_paise, NEW.platform_fee_paise, NEW.gateway_fee_paise) THEN
                RAISE EXCEPTION 'escrow tranche agreed terms are immutable' USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END
        $tranche$;
        """
    )
    op.execute(
        "CREATE TRIGGER trg_escrow_tranche_terms_immutable "
        "BEFORE UPDATE OR DELETE ON public.escrow_tranches FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_escrow_tranche_terms()"
    )


def downgrade() -> None:
    """Remove only Prompt 02's triggers/functions and restore the prior CHECK."""
    op.execute(
        "DROP TRIGGER IF EXISTS trg_booking_assignment_terms_immutable "
        "ON public.booking_assignments"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_escrow_tranche_terms_immutable ON public.escrow_tranches"
    )
    op.execute("DROP FUNCTION IF EXISTS public.guard_booking_assignment_terms()")
    op.execute("DROP FUNCTION IF EXISTS public.guard_escrow_tranche_terms()")
    op.execute(
        "ALTER TABLE public.jobs ADD CONSTRAINT ck_jobs_launch_timezone "
        "CHECK (time_zone = 'Asia/Kolkata')"
    )
