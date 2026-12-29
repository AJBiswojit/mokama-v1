"""Prompt 18 corrective gate (E-5/E-10/E-12): explicit risk escalation,
restricted-session marker, reconciliation dispositions.

Three minimal, additive contracts the Prompt 18 completion originally
claimed fit the 0009 schema (D-18-G) but the approved E-decisions require
explicitly:

1. ``risk_flags.status`` gains ``escalated`` (E-5 Option B): escalation is a
   first-class persisted state with its evidence preserved, never an audit
   marker on a ``reviewed`` row and never an automatic suspension.
2. ``auth_sessions.restricted`` marks sessions minted for suspended
   accounts (OD-8/E-10): a restricted session stays restricted after the
   account is restored, so an old restricted token can never silently gain
   ordinary privileges.
3. ``reconciliation_items`` gains an operational ``disposition``
   (acknowledged / investigated / resolved) kept distinct from economic
   settlement: acknowledging an item never hides the unresolved payment.
4. Final-closure least-privilege narrowing (owner §5): the runtime role's
   inherited table-level INSERT/UPDATE/DELETE on ``risk_flags`` and
   ``reconciliation_items`` is replaced with column-scoped grants, so the
   application role can append original evidence and record operational
   outcomes but can never rewrite the evidence itself (flag score/details,
   reconciliation item details/run/type) or delete rows. ``auth_sessions``
   keeps table-level grants: session rows are inherent runtime state.

Downgrade refuses while any of the new explicit facts exist, so no
escalation, restricted session or disposition is ever silently discarded.
Previously merged migrations are untouched.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0010_admin_ops"
down_revision: str | None = "0009_dispute_adjudication"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RISK_STATUS_CHECK = "ck_risk_flags_status_valid"


def upgrade() -> None:
    # 1. Explicit escalated risk status (E-5 Option B).
    op.execute(f"ALTER TABLE public.risk_flags DROP CONSTRAINT {_RISK_STATUS_CHECK}")
    op.execute(
        f"""ALTER TABLE public.risk_flags ADD CONSTRAINT {_RISK_STATUS_CHECK}
            CHECK (status IN ('open', 'reviewed', 'dismissed', 'escalated'))"""
    )
    # 2. Restricted-session marker (OD-8): existing sessions are ordinary.
    op.execute(
        """ALTER TABLE public.auth_sessions
           ADD COLUMN restricted boolean NOT NULL DEFAULT false"""
    )
    op.execute(
        """COMMENT ON COLUMN public.auth_sessions.restricted IS
           'Sessions minted while suspended (OD-8); sticky across refresh/restore.'"""
    )
    # 3. Reconciliation operational dispositions, distinct from settlement.
    op.execute(
        """ALTER TABLE public.reconciliation_items
           ADD COLUMN disposition character varying(16),
           ADD COLUMN disposition_by uuid REFERENCES public.admin_users(id) ON DELETE RESTRICT,
           ADD COLUMN disposition_at timestamptz"""
    )
    op.execute(
        """ALTER TABLE public.reconciliation_items
           ADD CONSTRAINT ck_reconciliation_items_disposition_valid
           CHECK (disposition IS NULL
                  OR disposition IN ('acknowledged', 'investigated', 'resolved'))"""
    )
    op.execute(
        "CREATE INDEX ix_reconciliation_items_disposition "
        "ON public.reconciliation_items (disposition, created_at)"
    )
    # 4. Least-privilege narrowing for the runtime role (final closure §5).
    #    Original evidence (who/what/when/how much) is append-only for
    #    mokama_app; operational outcomes stay writable. SELECT remains
    #    table-level; DELETE is removed from the runtime role entirely.
    op.execute("REVOKE INSERT, UPDATE, DELETE ON public.risk_flags FROM mokama_app")
    op.execute(
        "GRANT INSERT (id, user_id, flag_type, score, details, status, reviewed_by, reviewed_at) "
        "ON public.risk_flags TO mokama_app"
    )
    op.execute(
        "GRANT UPDATE (status, reviewed_by, reviewed_at, updated_at) "
        "ON public.risk_flags TO mokama_app"
    )
    op.execute(
        "REVOKE INSERT, UPDATE, DELETE ON public.reconciliation_items FROM mokama_app"
    )
    op.execute(
        "GRANT INSERT (id, run_id, tranche_id, item_type, details, resolved_by, resolved_at, "
        "disposition, disposition_by, disposition_at) "
        "ON public.reconciliation_items TO mokama_app"
    )
    op.execute(
        "GRANT UPDATE (resolved_by, resolved_at, disposition, disposition_by, disposition_at) "
        "ON public.reconciliation_items TO mokama_app"
    )


def downgrade() -> None:
    op.execute(
        """DO $$ BEGIN
       IF EXISTS (SELECT 1 FROM public.risk_flags WHERE status = 'escalated')
          OR EXISTS (SELECT 1 FROM public.auth_sessions WHERE restricted)
          OR EXISTS (SELECT 1 FROM public.reconciliation_items WHERE disposition IS NOT NULL)
       THEN RAISE EXCEPTION 'downgrade 0010 would lose admin-ops state'
            USING ERRCODE = '55000';
       END IF;
       END $$"""
    )
    # Restore the pre-narrowing table-level grants (kept symmetric so an
    # up -> down -> up round trip lands on identical privileges).
    op.execute("GRANT INSERT, UPDATE, DELETE ON public.risk_flags TO mokama_app")
    op.execute("GRANT INSERT, UPDATE, DELETE ON public.reconciliation_items TO mokama_app")
    op.execute("DROP INDEX public.ix_reconciliation_items_disposition")
    op.execute(
        "ALTER TABLE public.reconciliation_items "
        "DROP CONSTRAINT ck_reconciliation_items_disposition_valid, "
        "DROP COLUMN disposition_at, DROP COLUMN disposition_by, DROP COLUMN disposition"
    )
    op.execute("ALTER TABLE public.auth_sessions DROP COLUMN restricted")
    op.execute(f"ALTER TABLE public.risk_flags DROP CONSTRAINT {_RISK_STATUS_CHECK}")
    op.execute(
        f"""ALTER TABLE public.risk_flags ADD CONSTRAINT {_RISK_STATUS_CHECK}
            CHECK (status IN ('open', 'reviewed', 'dismissed'))"""
    )
