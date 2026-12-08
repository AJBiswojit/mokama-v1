"""Restricted runtime role and append-only, balanced ledger protections.

Revision ID: 0003_runtime_permissions
Revises: e1c2efb7c74c

The schema owner remains the only DDL-capable role. The runtime LOGIN role is
created without a password; deployment provisioning supplies one out of band.
Downgrade revokes database-scoped privileges and removes trigger objects but
never drops a cluster-wide role.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003_runtime_permissions"
down_revision: str | None = "e1c2efb7c74c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the restricted role, table grants and deferred ledger checks."""
    op.execute(
        """
        DO $role$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'mokama_app') THEN
                CREATE ROLE mokama_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
                    NOREPLICATION NOBYPASSRLS NOINHERIT;
            ELSIF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = 'mokama_app'
                  AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
                       OR rolbypassrls OR NOT rolcanlogin OR rolinherit)
            ) THEN
                RAISE EXCEPTION 'mokama_app exists with unsafe role attributes';
            END IF;
        END
        $role$;
        """
    )
    op.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
    op.execute("REVOKE ALL ON SCHEMA public FROM mokama_app")
    op.execute("GRANT USAGE ON SCHEMA public TO mokama_app")
    op.execute(
        """
        DO $grants$
        DECLARE table_name text;
        BEGIN
            FOR table_name IN
                SELECT c.relname
                FROM pg_catalog.pg_class AS c
                JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
                  AND c.relname <> 'alembic_version'
            LOOP
                EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', table_name);
                EXECUTE format('REVOKE ALL ON TABLE public.%I FROM mokama_app', table_name);
                IF table_name IN (
                    'ledger_entries', 'audit_log', 'honour_events', 'job_status_events',
                    'work_day_events', 'hourly_session_events', 'payment_events',
                    'provider_calls', 'outbox_events'
                ) THEN
                    EXECUTE format(
                        'GRANT SELECT, INSERT ON TABLE public.%I TO mokama_app', table_name
                    );
                ELSE
                    EXECUTE format(
                        'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO mokama_app',
                        table_name
                    );
                END IF;
            END LOOP;
        END
        $grants$;
        """
    )
    op.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")

    op.execute(
        """
        CREATE FUNCTION public.reject_ledger_entry_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $ledger$
        BEGIN
            RAISE EXCEPTION 'ledger entries are append-only; use compensating entries'
                USING ERRCODE = '55000';
        END
        $ledger$;
        """
    )
    op.execute(
        """
        CREATE FUNCTION public.guard_ledger_entry_insert()
        RETURNS trigger LANGUAGE plpgsql AS $ledger$
        DECLARE group_status text;
        BEGIN
            SELECT status INTO group_status FROM public.ledger_groups
             WHERE id = NEW.entry_group_id FOR UPDATE;
            IF group_status IS NULL THEN
                RAISE EXCEPTION 'ledger group % does not exist', NEW.entry_group_id
                    USING ERRCODE = '23503';
            END IF;
            IF group_status <> 'draft' THEN
                RAISE EXCEPTION 'entries may only be added to draft ledger groups'
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END
        $ledger$;
        """
    )
    op.execute(
        """
        CREATE FUNCTION public.guard_ledger_group_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $ledger$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'ledger groups cannot be deleted' USING ERRCODE = '55000';
            END IF;
            IF OLD.status = 'posted' THEN
                RAISE EXCEPTION 'posted ledger groups are immutable' USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END
        $ledger$;
        """
    )
    op.execute(
        """
        CREATE FUNCTION public.assert_posted_ledger_group_balanced()
        RETURNS trigger LANGUAGE plpgsql AS $ledger$
        DECLARE
            target_group uuid;
            group_status text;
            group_posted_at timestamptz;
            entry_count bigint;
            debit_total numeric;
            credit_total numeric;
        BEGIN
            IF TG_TABLE_NAME = 'ledger_groups' THEN
                target_group := NEW.id;
            ELSE
                target_group := NEW.entry_group_id;
            END IF;
            SELECT status, posted_at INTO group_status, group_posted_at
              FROM public.ledger_groups WHERE id = target_group;
            IF group_status IS DISTINCT FROM 'posted' THEN
                RETURN NULL;
            END IF;
            SELECT count(*),
                   coalesce(sum(amount_paise) FILTER (WHERE direction = 'debit'), 0),
                   coalesce(sum(amount_paise) FILTER (WHERE direction = 'credit'), 0)
              INTO entry_count, debit_total, credit_total
              FROM public.ledger_entries WHERE entry_group_id = target_group;
            IF entry_count = 0 OR debit_total <> credit_total OR group_posted_at IS NULL THEN
                RAISE EXCEPTION 'posted ledger group % must be non-empty, balanced and timestamped',
                    target_group USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END
        $ledger$;
        """
    )
    op.execute(
        "CREATE TRIGGER trg_ledger_entries_append_only BEFORE UPDATE OR DELETE "
        "ON public.ledger_entries FOR EACH ROW "
        "EXECUTE FUNCTION public.reject_ledger_entry_mutation()"
    )
    op.execute(
        "CREATE TRIGGER trg_ledger_entries_insert_draft_only BEFORE INSERT "
        "ON public.ledger_entries FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_ledger_entry_insert()"
    )
    op.execute(
        "CREATE TRIGGER trg_ledger_groups_immutable BEFORE UPDATE OR DELETE "
        "ON public.ledger_groups FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_ledger_group_mutation()"
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER trg_ledger_groups_balanced_when_posted "
        "AFTER INSERT OR UPDATE ON public.ledger_groups DEFERRABLE INITIALLY DEFERRED "
        "FOR EACH ROW EXECUTE FUNCTION public.assert_posted_ledger_group_balanced()"
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER trg_ledger_entries_keep_posted_group_balanced "
        "AFTER INSERT ON public.ledger_entries DEFERRABLE INITIALLY DEFERRED "
        "FOR EACH ROW EXECUTE FUNCTION public.assert_posted_ledger_group_balanced()"
    )


def downgrade() -> None:
    """Revoke app rights and remove triggers while preserving the global role."""
    for trigger, table in (
        ("trg_ledger_entries_append_only", "ledger_entries"),
        ("trg_ledger_entries_insert_draft_only", "ledger_entries"),
        ("trg_ledger_groups_immutable", "ledger_groups"),
        ("trg_ledger_groups_balanced_when_posted", "ledger_groups"),
        ("trg_ledger_entries_keep_posted_group_balanced", "ledger_entries"),
    ):
        op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON public.{table}")
    for function in (
        "reject_ledger_entry_mutation",
        "guard_ledger_entry_insert",
        "guard_ledger_group_mutation",
        "assert_posted_ledger_group_balanced",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS public.{function}()")
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM mokama_app")
    op.execute("REVOKE ALL ON SCHEMA public FROM mokama_app")
    op.execute("GRANT USAGE ON SCHEMA public TO PUBLIC")
