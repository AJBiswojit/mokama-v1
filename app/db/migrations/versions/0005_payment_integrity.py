"""Protect payment identities and narrow runtime lifecycle updates.

Revision ID: 0005_payment_integrity
Revises: 0004_schema_integrity

This migration adds no tables and preserves the established payment schema.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005_payment_integrity"
down_revision: str | None = "f1c8d3a65b92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_IDENTITIES: dict[str, tuple[str, ...]] = {
    "payment_accounts": (
        "id",
        "user_id",
        "provider",
        "provider_account_id",
        "payout_type",
        "masked_identifier",
    ),
    "funding_orders": (
        "id",
        "tranche_id",
        "assignment_id",
        "provider",
        "attempt_no",
        "expected_paise",
        "currency",
        "expires_at",
    ),
    "payment_captures": (
        "id",
        "funding_order_id",
        "tranche_id",
        "assignment_id",
        "provider",
        "provider_payment_id",
        "actual_paise",
        "currency",
        "provider_payload_hash",
    ),
    "payment_operations": (
        "id",
        "tranche_id",
        "assignment_id",
        "capture_id",
        "kind",
        "requested_amount_paise",
        "operation_key",
        "provider",
    ),
    "payment_events": (
        "id",
        "provider",
        "provider_event_id",
        "event_type",
        "payload",
        "signature_valid",
        "provider_reference",
    ),
    "provider_calls": (
        "id",
        "tranche_id",
        "operation",
        "idempotency_ref",
        "request",
    ),
    "external_payment_records": (
        "id",
        "assignment_id",
        "payment_mode",
        "work_day_id",
        "session_id",
        "agreed_due_paise",
    ),
    "external_payment_declarations": (
        "id",
        "record_id",
        "declared_by",
        "amount_paise",
        "method",
        "masked_reference",
        "declaration_key",
        "declared_at",
        "expires_at",
    ),
}


_UPDATE_COLUMNS: dict[str, tuple[str, ...]] = {
    "payment_accounts": (
        "kyc_status",
        "kyc_reason",
        "verified_at",
        "updated_at",
    ),
    "funding_orders": ("provider_order_id", "status", "last_attempt_at", "updated_at"),
    "payment_captures": ("captured_at", "disposition"),
    "payment_operations": (
        "confirmed_amount_paise",
        "status",
        "provider_reference",
        "attempts",
        "last_error",
        "next_retry_at",
        "confirmed_at",
        "updated_at",
    ),
    "external_payment_records": (
        "confirmed_total_paise",
        "balance_paise",
        "state",
        "version",
        "updated_at",
    ),
    "external_payment_declarations": (
        "status",
        "responded_at",
        "responded_by",
        "updated_at",
    ),
    "payment_events": (
        "status",
        "processed_at",
        "error",
        "lease_token",
        "lease_expires_at",
        "attempts",
        "next_attempt_at",
        "updated_at",
    ),
    "provider_calls": (
        "status",
        "attempts",
        "next_retry_at",
        "response",
        "updated_at",
    ),
}


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION public.guard_payment_identity()
        RETURNS trigger LANGUAGE plpgsql AS $payment_identity$
        DECLARE column_name text;
        BEGIN
            IF TG_TABLE_NAME = 'funding_orders' THEN
                IF OLD.provider_order_id IS NOT NULL
                   AND NEW.provider_order_id IS DISTINCT FROM OLD.provider_order_id THEN
                    RAISE EXCEPTION 'provider order identity cannot be replaced'
                        USING ERRCODE = '55000';
                END IF;
                IF OLD.status IN ('CAPTURED', 'FAILED', 'EXPIRED', 'CANCELLED')
                   AND NEW.status <> OLD.status THEN
                    RAISE EXCEPTION 'terminal funding order cannot transition'
                        USING ERRCODE = '55000';
                END IF;
            ELSIF TG_TABLE_NAME = 'payment_captures' THEN
                IF OLD.captured_at IS NOT NULL
                   AND NEW.captured_at IS DISTINCT FROM OLD.captured_at THEN
                    RAISE EXCEPTION 'capture time cannot be replaced'
                        USING ERRCODE = '55000';
                END IF;
                IF OLD.disposition <> 'PENDING_REVIEW'
                   AND NEW.disposition <> OLD.disposition THEN
                    RAISE EXCEPTION 'terminal capture disposition cannot transition'
                        USING ERRCODE = '55000';
                END IF;
            ELSIF TG_TABLE_NAME = 'payment_operations' THEN
                IF OLD.provider_reference IS NOT NULL
                   AND NEW.provider_reference IS DISTINCT FROM OLD.provider_reference THEN
                    RAISE EXCEPTION 'provider reference cannot be replaced'
                        USING ERRCODE = '55000';
                END IF;
                IF OLD.status IN ('CONFIRMED', 'FAILED') AND (
                    NEW.status <> OLD.status
                    OR ROW(NEW.confirmed_amount_paise, NEW.provider_reference, NEW.attempts,
                           NEW.last_error, NEW.next_retry_at, NEW.confirmed_at)
                       IS DISTINCT FROM
                       ROW(OLD.confirmed_amount_paise, OLD.provider_reference, OLD.attempts,
                           OLD.last_error, OLD.next_retry_at, OLD.confirmed_at)
                ) THEN
                    RAISE EXCEPTION 'terminal payment operation cannot change'
                        USING ERRCODE = '55000';
                END IF;
                IF NOT (
                    NEW.status = OLD.status
                    OR (OLD.status = 'REQUESTED' AND NEW.status IN ('SUBMITTED', 'FAILED'))
                    OR (OLD.status = 'SUBMITTED' AND NEW.status IN
                        ('UNKNOWN', 'CONFIRMED', 'FAILED'))
                    OR (OLD.status = 'UNKNOWN' AND NEW.status IN ('CONFIRMED', 'FAILED'))
                ) THEN
                    RAISE EXCEPTION 'invalid payment operation lifecycle transition'
                        USING ERRCODE = '55000';
                END IF;
            ELSIF TG_TABLE_NAME = 'provider_calls' THEN
                IF OLD.status IN ('succeeded', 'failed') AND (
                    NEW.status <> OLD.status
                    OR ROW(NEW.attempts, NEW.next_retry_at, NEW.response)
                       IS DISTINCT FROM ROW(OLD.attempts, OLD.next_retry_at, OLD.response)
                ) THEN
                    RAISE EXCEPTION 'terminal provider call cannot change'
                        USING ERRCODE = '55000';
                END IF;
                IF NOT (
                    NEW.status = OLD.status
                    OR (OLD.status = 'pending' AND NEW.status IN ('submitted', 'unknown', 'failed'))
                    OR (OLD.status = 'submitted' AND NEW.status IN
                        ('succeeded', 'unknown', 'failed'))
                    OR (OLD.status = 'unknown' AND NEW.status IN ('succeeded', 'failed'))
                ) THEN
                    RAISE EXCEPTION 'invalid provider call lifecycle transition'
                        USING ERRCODE = '55000';
                END IF;
            ELSIF TG_TABLE_NAME = 'payment_events' THEN
                IF OLD.status IN ('processed', 'ignored') AND NEW.status <> OLD.status THEN
                    RAISE EXCEPTION 'terminal payment event cannot transition'
                        USING ERRCODE = '55000';
                END IF;
                IF NOT (
                    NEW.status = OLD.status
                    OR (OLD.status = 'received' AND NEW.status IN
                        ('processing', 'failed', 'ignored', 'unresolved'))
                    OR (OLD.status = 'processing' AND NEW.status IN
                        ('processed', 'failed', 'unresolved', 'received'))
                    OR (OLD.status = 'unresolved' AND NEW.status IN
                        ('processing', 'processed', 'failed'))
                    OR (OLD.status = 'failed' AND NEW.status IN ('processing', 'unresolved'))
                ) THEN
                    RAISE EXCEPTION 'invalid payment event lifecycle transition'
                        USING ERRCODE = '55000';
                END IF;
            ELSIF TG_TABLE_NAME = 'payment_accounts' THEN
                IF OLD.kyc_status = 'verified' AND (
                    NEW.kyc_status <> 'verified'
                    OR ROW(NEW.kyc_reason, NEW.verified_at)
                       IS DISTINCT FROM ROW(OLD.kyc_reason, OLD.verified_at)
                ) THEN
                    RAISE EXCEPTION 'verified payout state cannot change'
                        USING ERRCODE = '55000';
                END IF;
            ELSIF TG_TABLE_NAME = 'external_payment_records' THEN
                IF NEW.confirmed_total_paise < OLD.confirmed_total_paise
                   OR NEW.balance_paise > OLD.balance_paise
                   OR NEW.version < OLD.version THEN
                    RAISE EXCEPTION 'external payment totals and version cannot regress'
                        USING ERRCODE = '55000';
                END IF;
            ELSIF TG_TABLE_NAME = 'external_payment_declarations' THEN
                IF OLD.status <> 'PENDING' AND (
                    NEW.status <> OLD.status
                    OR ROW(NEW.responded_at, NEW.responded_by)
                       IS DISTINCT FROM ROW(OLD.responded_at, OLD.responded_by)
                ) THEN
                    RAISE EXCEPTION 'terminal external declaration cannot change'
                        USING ERRCODE = '55000';
                END IF;
                IF OLD.status = 'PENDING' AND NEW.status NOT IN
                    ('PENDING', 'CONFIRMED', 'CONTESTED', 'EXPIRED') THEN
                    RAISE EXCEPTION 'invalid external declaration lifecycle transition'
                        USING ERRCODE = '55000';
                END IF;
            END IF;
            FOREACH column_name IN ARRAY TG_ARGV LOOP
                IF to_jsonb(NEW) -> column_name IS DISTINCT FROM to_jsonb(OLD) -> column_name THEN
                    RAISE EXCEPTION 'immutable payment identity field changed on %', TG_TABLE_NAME
                        USING ERRCODE = '55000';
                END IF;
            END LOOP;
            RETURN NEW;
        END
        $payment_identity$;
        """
    )
    for table, columns in _IDENTITIES.items():
        args = ", ".join("'" + column + "'" for column in columns)
        op.execute(
            f"CREATE TRIGGER guard_{table}_identity BEFORE UPDATE ON public.{table} "
            f"FOR EACH ROW EXECUTE FUNCTION public.guard_payment_identity({args})"
        )
    for table in _IDENTITIES:
        op.execute(f"REVOKE DELETE ON TABLE public.{table} FROM mokama_app")
    for table, columns in _UPDATE_COLUMNS.items():
        op.execute(f"REVOKE UPDATE ON TABLE public.{table} FROM mokama_app")
        names = ", ".join(columns)
        op.execute(f"GRANT UPDATE ({names}) ON TABLE public.{table} TO mokama_app")


def downgrade() -> None:
    op.execute(
        """
        DO $guard$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.payment_accounts)
               OR EXISTS (SELECT 1 FROM public.payment_operations)
               OR EXISTS (SELECT 1 FROM public.payment_events)
               OR EXISTS (SELECT 1 FROM public.provider_calls)
               OR EXISTS (SELECT 1 FROM public.payment_captures)
               OR EXISTS (SELECT 1 FROM public.funding_orders)
               OR EXISTS (SELECT 1 FROM public.external_payment_records)
               OR EXISTS (SELECT 1 FROM public.external_payment_declarations) THEN
                RAISE EXCEPTION 'refusing to remove payment integrity protections'
                    USING DETAIL = 'finance data is populated';
            END IF;
        END
        $guard$
        """
    )
    for table, columns in _UPDATE_COLUMNS.items():
        names = ", ".join(columns)
        op.execute(f"REVOKE UPDATE ({names}) ON TABLE public.{table} FROM mokama_app")
        if table not in {"payment_events", "provider_calls"}:
            op.execute(f"GRANT UPDATE, DELETE ON TABLE public.{table} TO mokama_app")
    for table in reversed(tuple(_IDENTITIES)):
        op.execute(f"DROP TRIGGER guard_{table}_identity ON public.{table}")
    op.execute("DROP FUNCTION public.guard_payment_identity()")
