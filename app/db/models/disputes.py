"""Financial disputes, post-settlement complaints, messages and evidence."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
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


__all__ = ["Dispute", "DisputeEvidence", "DisputeMessage"]
