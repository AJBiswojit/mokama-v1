"""Escrow, provider operations, append-only ledger and RECORD_ONLY money records."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.models.common import CreatedAt, Timestamped, UUIDPrimaryKey
from app.db.models.enums import (
    CaptureDisposition,
    ExternalDeclarationStatus,
    ExternalPaymentMethod,
    FundingOrderStatus,
    KYCStatus,
    LedgerAccount,
    LedgerDirection,
    LedgerGroupStatus,
    PaymentEventStatus,
    PaymentMode,
    PaymentOperationKind,
    PaymentOperationStatus,
    PaymentProvider,
    PayoutType,
    ProviderCallOperation,
    ProviderCallStatus,
    ReconciliationItemType,
    ReconciliationStatus,
    TrancheKind,
    TrancheStatus,
    WorkPaymentState,
    enum_check,
)


class PaymentAccount(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "payment_accounts"
    __table_args__ = (
        UniqueConstraint("user_id", "provider"),
        enum_check(PaymentProvider, column="provider", name="provider_valid"),
        enum_check(PayoutType, column="payout_type", name="payout_type_valid"),
        enum_check(KYCStatus, column="kyc_status", name="kyc_status_valid"),
        Index("ix_payment_accounts_user_kyc", "user_id", "kyc_status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(24), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(200), nullable=False)
    payout_type: Mapped[str] = mapped_column(String(16), nullable=False)
    masked_identifier: Mapped[str] = mapped_column(String(128), nullable=False)
    kyc_status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default="not_started"
    )
    kyc_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class EscrowTranche(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "escrow_tranches"
    __table_args__ = (
        UniqueConstraint("id", "assignment_id"),
        ForeignKeyConstraint(
            ["assignment_id", "payment_mode"],
            ["booking_assignments.id", "booking_assignments.payment_mode"],
            name="assignment_escrow_mode",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["work_day_id", "assignment_id"],
            ["work_days.id", "work_days.assignment_id"],
            name="work_day_assignment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["session_id", "assignment_id"],
            ["hourly_sessions.id", "hourly_sessions.assignment_id"],
            name="session_assignment",
            ondelete="RESTRICT",
        ),
        CheckConstraint("payment_mode = 'ESCROW'", name="escrow_only"),
        CheckConstraint("num_nonnulls(work_day_id, session_id) = 1", name="exactly_one_work_unit"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        CheckConstraint(
            "platform_fee_paise >= 0 AND gateway_fee_paise >= 0", name="fees_nonnegative"
        ),
        CheckConstraint(
            "released_to_worker_paise >= 0 AND refunded_to_employer_paise >= 0",
            name="settled_nonnegative",
        ),
        CheckConstraint(
            "released_to_worker_paise + refunded_to_employer_paise <= amount_paise",
            name="settled_within_requested_amount",
        ),
        enum_check(PaymentMode, column="payment_mode", name="payment_mode_valid"),
        enum_check(TrancheKind, column="kind", name="kind_valid"),
        enum_check(TrancheStatus, column="status", name="status_valid"),
        Index(
            "uq_escrow_base_day",
            "assignment_id",
            "work_day_id",
            "kind",
            unique=True,
            postgresql_where=text("kind = 'day'"),
        ),
        Index(
            "uq_escrow_base_hourly",
            "assignment_id",
            "session_id",
            "kind",
            unique=True,
            postgresql_where=text("kind = 'hourly'"),
        ),
        Index(
            "uq_escrow_occurrence",
            "assignment_id",
            "occurrence_key",
            unique=True,
            postgresql_where=text("occurrence_key IS NOT NULL"),
        ),
        Index("ix_escrow_tranches_assignment", "assignment_id"),
        Index("ix_escrow_tranches_status_hold", "status", "hold_until"),
        Index("ix_escrow_tranches_funding_deadline", "funding_deadline"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    payment_mode: Mapped[str] = mapped_column(String(16), nullable=False, server_default="ESCROW")
    work_day_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    session_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    occurrence_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    platform_fee_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    gateway_fee_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="PENDING_FUNDING"
    )
    released_to_worker_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    refunded_to_employer_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    hold_until: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    funding_deadline: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    funded_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    released_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    refunded_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class FundingOrder(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "funding_orders"
    __table_args__ = (
        UniqueConstraint("provider", "provider_order_id"),
        UniqueConstraint("tranche_id", "attempt_no"),
        UniqueConstraint("id", "tranche_id", "assignment_id"),
        ForeignKeyConstraint(
            ["tranche_id", "assignment_id"],
            ["escrow_tranches.id", "escrow_tranches.assignment_id"],
            name="tranche_assignment",
            ondelete="RESTRICT",
        ),
        CheckConstraint("attempt_no > 0", name="attempt_positive"),
        CheckConstraint("expected_paise > 0", name="expected_positive"),
        enum_check(PaymentProvider, column="provider", name="provider_valid"),
        enum_check(FundingOrderStatus, column="status", name="status_valid"),
        Index(
            "uq_funding_orders_active_tranche",
            "tranche_id",
            unique=True,
            postgresql_where=text("status IN ('REQUESTED', 'READY', 'OPEN', 'PARTIALLY_CAPTURED')"),
        ),
        Index("ix_funding_orders_assignment_status", "assignment_id", "status"),
        Index("ix_funding_orders_expiry", "expires_at"),
    )

    tranche_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    provider: Mapped[str] = mapped_column(String(24), nullable=False)
    provider_order_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="INR")
    expires_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, server_default="REQUESTED")
    last_attempt_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class PaymentCapture(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "payment_captures"
    __table_args__ = (
        UniqueConstraint("provider", "provider_payment_id"),
        UniqueConstraint("id", "tranche_id", "assignment_id"),
        ForeignKeyConstraint(
            ["funding_order_id", "tranche_id", "assignment_id"],
            ["funding_orders.id", "funding_orders.tranche_id", "funding_orders.assignment_id"],
            name="funding_order_tranche_assignment",
            ondelete="RESTRICT",
        ),
        CheckConstraint("actual_paise > 0", name="actual_amount_positive"),
        CheckConstraint("currency = 'INR'", name="currency_inr"),
        enum_check(PaymentProvider, column="provider", name="provider_valid"),
        enum_check(CaptureDisposition, column="disposition", name="disposition_valid"),
        Index("ix_payment_captures_tranche_disposition", "tranche_id", "disposition"),
        Index("ix_payment_captures_assignment", "assignment_id"),
        Index("ix_payment_captures_captured_at", "captured_at"),
    )

    funding_order_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    tranche_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    provider: Mapped[str] = mapped_column(String(24), nullable=False)
    provider_payment_id: Mapped[str] = mapped_column(String(200), nullable=False)
    actual_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="INR")
    captured_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    disposition: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="PENDING_REVIEW"
    )
    provider_payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class PaymentOperation(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "payment_operations"
    __table_args__ = (
        UniqueConstraint("operation_key"),
        UniqueConstraint("id", "tranche_id", "assignment_id"),
        ForeignKeyConstraint(
            ["tranche_id", "assignment_id"],
            ["escrow_tranches.id", "escrow_tranches.assignment_id"],
            name="tranche_assignment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["capture_id", "tranche_id", "assignment_id"],
            [
                "payment_captures.id",
                "payment_captures.tranche_id",
                "payment_captures.assignment_id",
            ],
            name="capture_tranche_assignment",
            ondelete="RESTRICT",
        ),
        CheckConstraint("requested_amount_paise > 0", name="requested_amount_positive"),
        CheckConstraint(
            "confirmed_amount_paise IS NULL OR confirmed_amount_paise >= 0",
            name="confirmed_amount_nonnegative",
        ),
        CheckConstraint(
            "confirmed_amount_paise IS NULL OR confirmed_amount_paise <= requested_amount_paise",
            name="confirmed_within_requested",
        ),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        CheckConstraint(
            "status <> 'CONFIRMED' OR "
            "(confirmed_amount_paise IS NOT NULL AND confirmed_at IS NOT NULL)",
            name="confirmed_fields_present",
        ),
        enum_check(PaymentOperationKind, column="kind", name="kind_valid"),
        enum_check(PaymentOperationStatus, column="status", name="status_valid"),
        enum_check(PaymentProvider, column="provider", name="provider_valid"),
        Index("ix_payment_operations_tranche_status", "tranche_id", "status"),
        Index("ix_payment_operations_retry", "status", "next_retry_at"),
    )

    tranche_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    capture_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    confirmed_amount_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="REQUESTED")
    operation_key: Mapped[str] = mapped_column(String(255), nullable=False)
    provider: Mapped[str] = mapped_column(String(24), nullable=False)
    provider_reference: Mapped[str | None] = mapped_column(String(200), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    confirmed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class LedgerGroup(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "ledger_groups"
    __table_args__ = (
        UniqueConstraint("operation_event_key"),
        UniqueConstraint("id", "tranche_id"),
        ForeignKeyConstraint(
            ["tranche_id", "assignment_id"],
            ["escrow_tranches.id", "escrow_tranches.assignment_id"],
            name="tranche_assignment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["capture_id", "tranche_id", "assignment_id"],
            [
                "payment_captures.id",
                "payment_captures.tranche_id",
                "payment_captures.assignment_id",
            ],
            name="capture_tranche_assignment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operation_id", "tranche_id", "assignment_id"],
            [
                "payment_operations.id",
                "payment_operations.tranche_id",
                "payment_operations.assignment_id",
            ],
            name="operation_tranche_assignment",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "num_nonnulls(capture_id, operation_id) = 1", name="exactly_one_financial_source"
        ),
        CheckConstraint("currency = 'INR'", name="currency_inr"),
        enum_check(LedgerGroupStatus, column="status", name="status_valid"),
        Index("ix_ledger_groups_tranche_created", "tranche_id", "created_at"),
        Index("ix_ledger_groups_status", "status"),
        Index(
            "uq_ledger_groups_capture",
            "capture_id",
            "phase",
            unique=True,
            postgresql_where=text("capture_id IS NOT NULL"),
        ),
        Index(
            "uq_ledger_groups_operation_phase",
            "operation_id",
            "phase",
            unique=True,
            postgresql_where=text("operation_id IS NOT NULL"),
        ),
        CheckConstraint("phase IN ('legacy','P1','P2','P3','P4','P5')", name="phase_valid"),
        CheckConstraint(
            "phase = 'legacy' OR (phase IN ('P1','P5') AND capture_id IS NOT NULL) "
            "OR (phase IN ('P2','P3','P4') AND operation_id IS NOT NULL)",
            name="phase_source_valid",
        ),
    )

    tranche_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    capture_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    operation_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    operation_event_key: Mapped[str] = mapped_column(String(255), nullable=False)
    phase: Mapped[str] = mapped_column(String(16), nullable=False, server_default="legacy")
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="INR")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="draft")
    occurred_at: Mapped[dt.datetime] = mapped_column(nullable=False, server_default=text("now()"))
    posted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class LedgerEntry(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        UniqueConstraint("entry_group_id", "line_no"),
        ForeignKeyConstraint(
            ["entry_group_id", "tranche_id"],
            ["ledger_groups.id", "ledger_groups.tranche_id"],
            name="group_tranche",
            ondelete="RESTRICT",
        ),
        CheckConstraint("line_no >= 0", name="line_no_nonnegative"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        enum_check(LedgerAccount, column="account", name="account_valid"),
        enum_check(LedgerDirection, column="direction", name="direction_valid"),
        Index("ix_ledger_entries_tranche", "tranche_id"),
        Index("ix_ledger_entries_account_created", "account", "created_at"),
    )

    entry_group_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    tranche_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    account: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)


class PaymentEvent(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "payment_events"
    __table_args__ = (
        UniqueConstraint("provider", "provider_event_id"),
        enum_check(PaymentProvider, column="provider", name="provider_valid"),
        enum_check(PaymentEventStatus, column="status", name="status_valid"),
        Index("ix_payment_events_status_received", "status", "created_at"),
        Index("ix_payment_events_provider_reference", "provider", "provider_reference"),
        Index("ix_payment_events_retry", "status", "next_attempt_at"),
    )

    provider: Mapped[str] = mapped_column(String(24), nullable=False)
    provider_event_id: Mapped[str] = mapped_column(String(200), nullable=False)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    signature_valid: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="received")
    provider_reference: Mapped[str | None] = mapped_column(String(200), nullable=True)
    processed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    lease_expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    fencing_token: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class ProviderCall(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "provider_calls"
    __table_args__ = (
        UniqueConstraint("idempotency_ref"),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        enum_check(ProviderCallOperation, column="operation", name="operation_valid"),
        enum_check(ProviderCallStatus, column="status", name="status_valid"),
        Index("ix_provider_calls_tranche_operation", "tranche_id", "operation"),
        Index("ix_provider_calls_retry", "status", "next_retry_at"),
    )

    tranche_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("escrow_tranches.id", ondelete="RESTRICT"), nullable=False
    )
    operation: Mapped[str] = mapped_column(String(24), nullable=False)
    idempotency_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    request: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_retry_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class PaymentProviderAttempt(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "payment_provider_attempts"
    __table_args__ = (
        UniqueConstraint("operation_key", "attempt_no", name="uq_payment_attempt_key"),
        CheckConstraint("attempt_no > 0", name="attempt_positive"),
        enum_check(PaymentProvider, column="provider", name="provider_valid"),
        Index("ix_payment_attempt_reference", "provider", "provider_reference"),
    )

    operation_key: Mapped[str] = mapped_column(String(255), nullable=False)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    provider: Mapped[str] = mapped_column(String(24), nullable=False)
    request: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_reference: Mapped[str | None] = mapped_column(String(200), nullable=True)


class ReconciliationRun(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "reconciliation_runs"
    __table_args__ = (
        UniqueConstraint("run_date", "provider"),
        CheckConstraint("matched >= 0 AND mismatched >= 0", name="counts_nonnegative"),
        enum_check(PaymentProvider, column="provider", name="provider_valid"),
        enum_check(ReconciliationStatus, column="status", name="status_valid"),
        Index("ix_reconciliation_runs_status_date", "status", "run_date"),
    )

    run_date: Mapped[dt.date] = mapped_column(nullable=False)
    provider: Mapped[str] = mapped_column(String(24), nullable=False)
    matched: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    mismatched: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="running")
    completed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class ReconciliationItem(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "reconciliation_items"
    __table_args__ = (
        Index("ix_reconciliation_items_run_type", "run_id", "item_type"),
        Index("ix_reconciliation_items_tranche", "tranche_id"),
        Index("ix_reconciliation_items_disposition", "disposition", "created_at"),
        enum_check(ReconciliationItemType, column="item_type", name="item_type_valid"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("reconciliation_runs.id", ondelete="RESTRICT"), nullable=False
    )
    tranche_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("escrow_tranches.id", ondelete="RESTRICT"), nullable=True
    )
    item_type: Mapped[str] = mapped_column(String(32), nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    resolved_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    # 0010_admin_ops: operational disposition (acknowledged / investigated /
    # resolved) — distinct from economic settlement of the underlying payment.
    disposition: Mapped[str | None] = mapped_column(String(16), nullable=True)
    disposition_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    disposition_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class ExternalPaymentRecord(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "external_payment_records"
    __table_args__ = (
        UniqueConstraint("id", "assignment_id"),
        ForeignKeyConstraint(
            ["assignment_id", "payment_mode"],
            ["booking_assignments.id", "booking_assignments.payment_mode"],
            name="assignment_record_only_mode",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["work_day_id", "assignment_id"],
            ["work_days.id", "work_days.assignment_id"],
            name="work_day_assignment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["session_id", "assignment_id"],
            ["hourly_sessions.id", "hourly_sessions.assignment_id"],
            name="session_assignment",
            ondelete="RESTRICT",
        ),
        CheckConstraint("payment_mode = 'RECORD_ONLY'", name="record_only_mode"),
        CheckConstraint("num_nonnulls(work_day_id, session_id) = 1", name="exactly_one_work_unit"),
        CheckConstraint("agreed_due_paise >= 0", name="agreed_due_nonnegative"),
        CheckConstraint(
            "confirmed_total_paise >= 0 AND balance_paise >= 0 AND waived_paise >= 0",
            name="totals_nonnegative",
        ),
        CheckConstraint(
            "confirmed_total_paise + balance_paise + waived_paise = agreed_due_paise",
            name="due_is_confirmed_balance_waived",
        ),
        CheckConstraint("version > 0", name="version_positive"),
        CheckConstraint("kind IN ('primary', 'cancellation_supplement')", name="kind_valid"),
        CheckConstraint(
            "(kind = 'primary' AND occurrence_key IS NULL) "
            "OR (kind = 'cancellation_supplement' AND occurrence_key IS NOT NULL)",
            name="kind_occurrence_coherent",
        ),
        enum_check(PaymentMode, column="payment_mode", name="payment_mode_valid"),
        enum_check(WorkPaymentState, column="state", name="state_valid"),
        Index("ix_external_payment_records_assignment", "assignment_id"),
        Index("ix_external_payment_records_state", "state"),
        # Exactly one primary obligation per work unit; cancellation
        # supplements are additional rows keyed by their occurrence.
        Index(
            "uq_epr_primary_work_day",
            "work_day_id",
            unique=True,
            postgresql_where=text("kind = 'primary'"),
        ),
        Index(
            "uq_epr_primary_session",
            "session_id",
            unique=True,
            postgresql_where=text("kind = 'primary'"),
        ),
        Index(
            "uq_epr_occurrence_key",
            "occurrence_key",
            unique=True,
            postgresql_where=text("occurrence_key IS NOT NULL"),
        ),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False, server_default="primary")
    occurrence_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payment_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="RECORD_ONLY"
    )
    work_day_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    session_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    agreed_due_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    confirmed_total_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    balance_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    waived_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    state: Mapped[str] = mapped_column(String(32), nullable=False, server_default="OUTSTANDING")
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    updated_at: Mapped[dt.datetime] = mapped_column(
        nullable=False, server_default=text("now()"), onupdate=text("now()")
    )


class ExternalPaymentDeclaration(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "external_payment_declarations"
    __table_args__ = (
        UniqueConstraint("declaration_key"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        enum_check(ExternalPaymentMethod, column="method", name="method_valid"),
        enum_check(ExternalDeclarationStatus, column="status", name="status_valid"),
        Index("ix_external_payment_declarations_record_status", "record_id", "status"),
        Index("ix_external_payment_declarations_declared_by", "declared_by", "declared_at"),
        Index("ix_external_payment_declarations_expiry", "status", "expires_at"),
    )

    record_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("external_payment_records.id", ondelete="RESTRICT"), nullable=False
    )
    declared_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    method: Mapped[str] = mapped_column(String(20), nullable=False)
    masked_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    declaration_key: Mapped[str] = mapped_column(String(255), nullable=False)
    declared_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="PENDING")
    expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    responded_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    responded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )


__all__ = [
    "EscrowTranche",
    "ExternalPaymentDeclaration",
    "ExternalPaymentRecord",
    "FundingOrder",
    "LedgerEntry",
    "LedgerGroup",
    "PaymentAccount",
    "PaymentCapture",
    "PaymentEvent",
    "PaymentOperation",
    "ProviderCall",
    "ReconciliationItem",
    "ReconciliationRun",
]
