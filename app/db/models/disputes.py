"""Financial disputes, post-settlement complaints, messages and evidence."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.models.common import CreatedAt, Timestamped, UUIDPrimaryKey
from app.db.models.enums import (
    DisputeCategory,
    DisputeDecision,
    DisputeKind,
    DisputeScopeType,
    DisputeSettlementStatus,
    DisputeStatus,
    MessageAuthorType,
    UserRole,
    enum_check,
)

_OPEN_DISPUTE_STATUSES = ", ".join(
    f"'{status.value}'"
    for status in (
        DisputeStatus.OPEN,
        DisputeStatus.AWAITING_RESPONSE,
        DisputeStatus.UNDER_REVIEW,
        DisputeStatus.ESCALATED,
    )
)


class Dispute(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "disputes"
    __table_args__ = (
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
        CheckConstraint(
            "(scope_type = 'job' AND job_id IS NOT NULL AND assignment_id IS NULL "
            "AND work_day_id IS NULL AND session_id IS NULL) OR "
            "(scope_type = 'assignment' AND job_id IS NULL AND assignment_id IS NOT NULL "
            "AND work_day_id IS NULL AND session_id IS NULL) OR "
            "(scope_type = 'work_day' AND job_id IS NULL AND assignment_id IS NOT NULL "
            "AND work_day_id IS NOT NULL AND session_id IS NULL) OR "
            "(scope_type = 'hourly_session' AND job_id IS NULL AND assignment_id IS NOT NULL "
            "AND work_day_id IS NULL AND session_id IS NOT NULL)",
            name="scope_matches_typed_fk",
        ),
        CheckConstraint(
            "split_worker_pct IS NULL OR split_worker_pct BETWEEN 0 AND 100", name="split_pct_range"
        ),
        CheckConstraint(
            "(decision = 'SPLIT' AND split_worker_pct IS NOT NULL) OR "
            "(decision IS DISTINCT FROM 'SPLIT' AND split_worker_pct IS NULL)",
            name="split_pct_matches_decision",
        ),
        CheckConstraint(
            "fault_finding IS NULL OR fault_finding IN ('fault', 'no_fault')",
            name="fault_finding_valid",
        ),
        CheckConstraint(
            "(fault_attributed_to_user_id IS NULL OR fault_finding = 'fault') AND "
            "(fault_finding IS DISTINCT FROM 'fault' "
            "OR fault_attributed_to_user_id IS NOT NULL) AND "
            "(fault_finding IS DISTINCT FROM 'no_fault' OR fault_attributed_to_user_id IS NULL)",
            name="fault_coherence",
        ),
        CheckConstraint(
            "fault_attributed_to_user_id IS NULL "
            "OR fault_attributed_to_user_id IN (raised_by, against_user_id)",
            name="fault_attributed_to_party",
        ),
        CheckConstraint(
            "decision IS DISTINCT FROM 'NEUTRAL' OR fault_attributed_to_user_id IS NULL",
            name="neutral_never_attributes_fault",
        ),
        CheckConstraint(
            "neutral_worker_pct IS NULL OR neutral_worker_pct BETWEEN 0 AND 100",
            name="neutral_pct_range",
        ),
        CheckConstraint(
            "neutral_worker_pct IS NULL OR decision = 'NEUTRAL'",
            name="neutral_pct_matches_decision",
        ),
        CheckConstraint(
            "(eligible_adjudicable_paise IS NULL OR eligible_adjudicable_paise >= 0) AND "
            "(worker_allocation_paise IS NULL OR worker_allocation_paise >= 0) AND "
            "(employer_allocation_paise IS NULL OR employer_allocation_paise >= 0) AND "
            "(outstanding_paise IS NULL OR outstanding_paise >= 0)",
            name="decision_amounts_nonnegative",
        ),
        CheckConstraint(
            "response_due_at IS NULL OR response_due_at >= created_at",
            name="response_due_after_creation",
        ),
        CheckConstraint(
            "sla_due_at IS NULL OR sla_due_at >= created_at", name="sla_due_after_creation"
        ),
        enum_check(DisputeScopeType, column="scope_type", name="scope_type_valid"),
        enum_check(DisputeKind, column="kind", name="kind_valid"),
        enum_check(DisputeStatus, column="status", name="status_valid"),
        enum_check(DisputeCategory, column="category", name="category_valid"),
        enum_check(DisputeDecision, column="decision", name="decision_valid"),
        enum_check(
            DisputeSettlementStatus, column="settlement_status", name="settlement_status_valid"
        ),
        enum_check(UserRole, column="raised_by_role", name="raised_by_role_valid"),
        Index("ix_disputes_status_sla", "status", "sla_due_at"),
        Index("ix_disputes_kind_settlement", "kind", "settlement_status"),
        Index("ix_disputes_raised_by", "raised_by", "created_at"),
        Index("ix_disputes_assignment", "assignment_id"),
        Index(
            "uq_disputes_open_job_kind",
            "job_id",
            "kind",
            unique=True,
            postgresql_where=text(f"scope_type = 'job' AND status IN ({_OPEN_DISPUTE_STATUSES})"),
        ),
        Index(
            "uq_disputes_open_assignment_kind",
            "assignment_id",
            "kind",
            unique=True,
            postgresql_where=text(
                f"scope_type = 'assignment' AND status IN ({_OPEN_DISPUTE_STATUSES})"
            ),
        ),
        Index(
            "uq_disputes_open_work_day_kind",
            "work_day_id",
            "kind",
            unique=True,
            postgresql_where=text(
                f"scope_type = 'work_day' AND status IN ({_OPEN_DISPUTE_STATUSES})"
            ),
        ),
        Index(
            "uq_disputes_open_session_kind",
            "session_id",
            "kind",
            unique=True,
            postgresql_where=text(
                f"scope_type = 'hourly_session' AND status IN ({_OPEN_DISPUTE_STATUSES})"
            ),
        ),
    )

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(24), nullable=False)
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=True
    )
    assignment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("booking_assignments.id", ondelete="RESTRICT"), nullable=True
    )
    work_day_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    session_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    raised_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    raised_by_role: Mapped[str] = mapped_column(String(16), nullable=False)
    against_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, server_default="OPEN")
    response_due_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    sla_due_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    overdue_flagged_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    assigned_admin_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    decision: Mapped[str | None] = mapped_column(String(24), nullable=True)
    split_worker_pct: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    decided_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    frivolous_flag: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    settlement_status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="NOT_APPLICABLE"
    )
    pre_dispute_state: Mapped[str | None] = mapped_column(String(40), nullable=True)
    resolution_deadline: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    #: First valid counterparty response instant (OD-12); NULL until then.
    responded_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    #: Explicit adjudicated fault finding; NULL only on historical rows that
    #: predate Prompt 17, where the finding is honestly unknown (OD-3).
    fault_finding: Mapped[str | None] = mapped_column(String(16), nullable=True)
    fault_attributed_to_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    evidence_assessment: Mapped[str | None] = mapped_column(Text, nullable=True)
    neutral_worker_pct: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    decision_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    eligible_adjudicable_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    worker_allocation_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    employer_allocation_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    outstanding_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class DisputeMessage(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "dispute_messages"
    __table_args__ = (
        enum_check(MessageAuthorType, column="author_type", name="author_type_valid"),
        Index("ix_dispute_messages_dispute_created", "dispute_id", "created_at"),
        Index("ix_dispute_messages_author", "author_type", "author_id"),
    )

    dispute_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("disputes.id", ondelete="RESTRICT"), nullable=False
    )
    author_type: Mapped[str] = mapped_column(String(16), nullable=False)
    author_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)


class DisputeEvidence(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "dispute_evidence"
    __table_args__ = (
        UniqueConstraint("dispute_id", "file_id"),
        Index("ix_dispute_evidence_submitted_by", "submitted_by"),
    )

    dispute_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("disputes.id", ondelete="RESTRICT"), nullable=False
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("files.id", ondelete="RESTRICT"), nullable=False
    )
    submitted_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class DisputeAllocation(UUIDPrimaryKey, Timestamped, Base):
    """Immutable per-tranche financial provenance of one adjudication (OD-5).

    One row per adjudicated tranche (ESCROW) or one row per RECORD_ONLY
    decision. Amounts are the decision-time snapshot; settlement progress
    evolves independently on payment operations and never rewrites this row.
    """

    __tablename__ = "dispute_allocations"
    __table_args__ = (
        CheckConstraint("basis IN ('ESCROW', 'RECORD_ONLY')", name="basis_valid"),
        CheckConstraint(
            "(basis = 'ESCROW' AND tranche_id IS NOT NULL AND external_record_id IS NULL) OR "
            "(basis = 'RECORD_ONLY' AND tranche_id IS NULL)",
            name="basis_matches_target",
        ),
        CheckConstraint(
            "gross_entitlement_paise >= 0 AND captured_paise >= 0 "
            "AND confirmed_worker_paise >= 0 AND committed_worker_paise >= 0 "
            "AND confirmed_employer_paise >= 0 AND committed_employer_paise >= 0 "
            "AND available_paise >= 0 AND protected_paise >= 0 AND eligible_paise >= 0 "
            "AND worker_new_paise >= 0 AND employer_refund_paise >= 0 "
            "AND outstanding_paise >= 0",
            name="amounts_nonnegative",
        ),
        CheckConstraint(
            "worker_new_paise + employer_refund_paise = protected_paise + eligible_paise",
            name="allocation_conserves",
        ),
        CheckConstraint(
            "protected_paise + eligible_paise <= available_paise OR basis = 'RECORD_ONLY'",
            name="allocation_within_available",
        ),
        Index(
            "uq_dispute_allocations_tranche",
            "dispute_id",
            "tranche_id",
            unique=True,
            postgresql_where=text("tranche_id IS NOT NULL"),
        ),
        Index(
            "uq_dispute_allocations_record_only",
            "dispute_id",
            "external_record_id",
            unique=True,
            postgresql_where=text("basis = 'RECORD_ONLY' AND external_record_id IS NOT NULL"),
        ),
        Index("ix_dispute_allocations_dispute", "dispute_id"),
        Index("ix_dispute_allocations_tranche", "tranche_id"),
    )

    dispute_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("disputes.id", ondelete="RESTRICT"), nullable=False
    )
    tranche_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("escrow_tranches.id", ondelete="RESTRICT"), nullable=True
    )
    external_record_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("external_payment_records.id", ondelete="RESTRICT"), nullable=True
    )
    basis: Mapped[str] = mapped_column(String(16), nullable=False)
    gross_entitlement_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    captured_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    confirmed_worker_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    committed_worker_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    confirmed_employer_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    committed_employer_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    available_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    protected_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    eligible_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    worker_new_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    employer_refund_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    outstanding_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")


__all__ = ["Dispute", "DisputeAllocation", "DisputeEvidence", "DisputeMessage"]
