"""Trust, safety, notifications, scheduler, durable messaging and privacy records."""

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
    SmallInteger,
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
    AIFeature,
    AuditActorType,
    DataRequestStatus,
    DataRequestType,
    DeliveryStatus,
    HonourAppealStatus,
    NotificationChannel,
    RiskFlagStatus,
    RiskFlagType,
    ScheduledActionErrorClass,
    ScheduledActionStatus,
    UserReportStatus,
    UserRole,
    enum_check,
)


class HonourEvent(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "honour_events"
    __table_args__ = (
        UniqueConstraint("idempotency_key"),
        UniqueConstraint("user_id", "role", "sequence_no"),
        UniqueConstraint("id", "user_id"),
        UniqueConstraint("id", "user_id", "role"),
        CheckConstraint("delta BETWEEN -100 AND 100", name="delta_range"),
        CheckConstraint("effective_delta BETWEEN -100 AND 100", name="effective_delta_range"),
        CheckConstraint("score_before BETWEEN 0 AND 100", name="score_before_range"),
        CheckConstraint("score_after BETWEEN 0 AND 100", name="score_after_range"),
        CheckConstraint("sequence_no > 0", name="sequence_positive"),
        CheckConstraint(
            "num_nonnulls(job_id, dispute_id, assignment_id) <= 1", name="one_optional_scope"
        ),
        # A correction may reverse only an event recorded for the same user and
        # role: (id, user_id, role) is the composite target, so an unrelated
        # subject's event can never be referenced.
        ForeignKeyConstraint(
            ["reverses_event_id", "user_id", "role"],
            ["honour_events.id", "honour_events.user_id", "honour_events.role"],
            name="reversal_same_subject",
            ondelete="RESTRICT",
        ),
        # A correction carrying an appeal must reverse the very event that
        # appeal is about: (id, honour_event_id) is unique on honour_appeals.
        ForeignKeyConstraint(
            ["appeal_id", "reverses_event_id"],
            ["honour_appeals.id", "honour_appeals.honour_event_id"],
            name="appeal_for_reversed_event",
            ondelete="RESTRICT",
        ),
        # Durable one-reversal-per-original protection (V1 contract).
        Index(
            "uq_honour_events_reverses_once",
            "reverses_event_id",
            unique=True,
            postgresql_where=text("reverses_event_id IS NOT NULL"),
        ),
        enum_check(UserRole, column="role", name="role_valid"),
        enum_check(AuditActorType, column="actor_type", name="actor_type_valid"),
        Index("ix_honour_events_user_role_sequence", "user_id", "role", "sequence_no"),
        Index("ix_honour_events_job", "job_id"),
        Index("ix_honour_events_dispute", "dispute_id"),
        Index("ix_honour_events_assignment", "assignment_id"),
        Index("ix_honour_events_appeal", "appeal_id"),
        # Prompt 11: bounded 90-day reliability window scans (completed_work /
        # worker_no_show occurrences per user+role) without reading the whole
        # per-user event chain.
        Index(
            "ix_honour_events_reliability_window",
            "user_id",
            "role",
            "event_type",
            "created_at",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    delta: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    effective_delta: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    score_before: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    score_after: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=True
    )
    dispute_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("disputes.id", ondelete="RESTRICT"), nullable=True
    )
    assignment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("booking_assignments.id", ondelete="RESTRICT"), nullable=True
    )
    reverses_event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("honour_events.id", ondelete="RESTRICT"), nullable=True
    )
    appeal_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("honour_appeals.id", ondelete="RESTRICT"), nullable=True
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)


class HonourAppeal(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "honour_appeals"
    __table_args__ = (
        UniqueConstraint("id", "honour_event_id"),
        ForeignKeyConstraint(
            ["honour_event_id", "appellant_id"],
            ["honour_events.id", "honour_events.user_id"],
            name="event_appellant",
            ondelete="RESTRICT",
        ),
        enum_check(HonourAppealStatus, column="state", name="state_valid"),
        Index(
            "uq_honour_appeals_open_event",
            "honour_event_id",
            unique=True,
            postgresql_where=text("state IN ('open', 'under_review')"),
        ),
        Index("ix_honour_appeals_reviewer_state", "reviewer_id", "state"),
    )

    honour_event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("honour_events.id", ondelete="RESTRICT"), nullable=False
    )
    appellant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    evidence: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(JSONB, nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="open")
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class Notification(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("dedupe_key"),
        UniqueConstraint("user_id", "stream_seq"),
        CheckConstraint("stream_seq > 0", name="stream_seq_positive"),
        CheckConstraint("template_version > 0", name="template_version_positive"),
        CheckConstraint("language IN ('en', 'hi', 'or')", name="language_valid"),
        CheckConstraint(
            "role_context IS NULL OR role_context IN ('worker', 'employer')",
            name="role_context_valid",
        ),
        Index("ix_notifications_user_read_created", "user_id", "read_at", "created_at"),
        Index("ix_notifications_user_stream_seq", "user_id", "stream_seq"),
        Index("ix_notifications_entity", "entity_type", "entity_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    notification_type: Mapped[str] = mapped_column(String(64), nullable=False)
    title_code: Mapped[str] = mapped_column(String(120), nullable=False)
    body_code: Mapped[str] = mapped_column(String(120), nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    language: Mapped[str] = mapped_column(String(2), nullable=False, server_default="en")
    template_version: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    role_context: Mapped[str | None] = mapped_column(String(16), nullable=True)
    rendered_title: Mapped[str | None] = mapped_column(String(240), nullable=True)
    rendered_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    stream_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    read_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class NotificationDelivery(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "notification_deliveries"
    __table_args__ = (
        UniqueConstraint("notification_id", "channel"),
        UniqueConstraint("operation_key"),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        CheckConstraint("fencing_token >= 0", name="fencing_token_nonnegative"),
        CheckConstraint(
            "outcome IS NULL OR outcome IN "
            "('accepted', 'retryable_failure', 'definitive_failure', 'uncertain', "
            "'confirmed', 'exhausted', 'deferred', 'blocked')",
            name="outcome_valid",
        ),
        enum_check(NotificationChannel, column="channel", name="channel_valid"),
        enum_check(DeliveryStatus, column="status", name="status_valid"),
        Index("ix_notification_deliveries_status_channel", "status", "channel"),
        Index("ix_notification_deliveries_ready", "status", "next_attempt_at", "lease_expires_at"),
        Index("ix_notification_deliveries_notification", "notification_id"),
        Index(
            "uq_notification_deliveries_provider_message",
            "channel",
            "provider_message_id",
            unique=True,
            postgresql_where=text("provider_message_id IS NOT NULL"),
        ),
    )

    notification_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("notifications.id", ondelete="RESTRICT"), nullable=False
    )
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="queued")
    provider_message_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    operation_key: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    lease_expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    last_attempt_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    accepted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    delivered_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    recipient_binding_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class NotificationPreference(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "notification_preferences"
    __table_args__ = (
        UniqueConstraint("user_id", "channel", "event_class"),
        enum_check(NotificationChannel, column="channel", name="channel_valid"),
        Index("ix_notification_preferences_user", "user_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    event_class: Mapped[str] = mapped_column(String(80), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))


class ScheduledAction(UUIDPrimaryKey, Timestamped, Base):
    """One durable scheduled action (Prompt 09 deadline engine, Part D7/M8).

    ``logical_key`` is the durable identity across *every* lifecycle state: a
    replayed schedule after completion, cancellation or terminal failure finds
    the same row instead of creating new work. Supersession never edits that
    identity; it cancels this row and links the authorized new generation.
    """

    __tablename__ = "scheduled_actions"
    __table_args__ = (
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        CheckConstraint("fencing_token >= 0", name="fencing_token_nonnegative"),
        CheckConstraint("generation >= 1", name="generation_positive"),
        CheckConstraint("superseded_by <> id", name="superseded_not_self"),
        CheckConstraint(
            "(status = 'cancelled') = (cancelled_at IS NOT NULL)",
            name="cancelled_state_coherent",
        ),
        CheckConstraint(
            "status <> 'failed' OR error_class IS NOT NULL",
            name="failed_has_error_class",
        ),
        CheckConstraint(
            "status <> 'done' OR completed_at IS NOT NULL",
            name="done_has_completed_at",
        ),
        enum_check(ScheduledActionStatus, column="status", name="status_valid"),
        enum_check(ScheduledActionErrorClass, column="error_class", name="error_class_valid"),
        UniqueConstraint("logical_key", name="uq_scheduled_actions_logical_key"),
        Index(
            "uq_scheduled_actions_active_entity",
            "action_type",
            "entity_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
        Index("ix_scheduled_actions_status_run_at", "status", "run_at"),
        Index("ix_scheduled_actions_expired_lease", "status", "lease_expires_at"),
    )

    action_type: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    logical_key: Mapped[str] = mapped_column(String(200), nullable=False)
    generation: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("1"))
    run_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    original_run_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    lease_token: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    lease_expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    claimed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    last_attempt_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    completed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    cancelled_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("scheduled_actions.id", ondelete="RESTRICT"), nullable=True
    )
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class OutboxEvent(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        UniqueConstraint("event_key"),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        CheckConstraint("fencing_token >= 0", name="fencing_token_nonnegative"),
        CheckConstraint("status IN ('pending', 'processed', 'failed')", name="status_valid"),
        Index("ix_outbox_events_unpublished", "status", "next_attempt_at"),
        Index("ix_outbox_events_aggregate", "aggregate_type", "aggregate_id"),
        Index("ix_outbox_events_lease", "lease_expires_at"),
    )

    event_key: Mapped[str] = mapped_column(String(255), nullable=False)
    event_type: Mapped[str] = mapped_column(String(120), nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    published_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    lease_expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    claimed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    last_attempt_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class AuditLog(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        enum_check(AuditActorType, column="actor_type", name="actor_type_valid"),
        Index("ix_audit_log_entity_created", "entity_type", "entity_id", "created_at"),
        Index("ix_audit_log_actor_created", "actor_type", "actor_id", "created_at"),
        Index("ix_audit_log_request_id", "request_id"),
    )

    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    action: Mapped[str] = mapped_column(String(120), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)


class RiskFlag(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "risk_flags"
    __table_args__ = (
        enum_check(RiskFlagType, column="flag_type", name="flag_type_valid"),
        enum_check(RiskFlagStatus, column="status", name="status_valid"),
        Index("ix_risk_flags_status_score", "status", "score"),
        Index("ix_risk_flags_user_status", "user_id", "status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    flag_type: Mapped[str] = mapped_column(String(40), nullable=False)
    score: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="open")
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    reviewed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class DataRequest(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "data_requests"
    __table_args__ = (
        enum_check(DataRequestType, column="request_type", name="request_type_valid"),
        enum_check(DataRequestStatus, column="status", name="status_valid"),
        Index("ix_data_requests_status_requested", "status", "requested_at"),
        Index("ix_data_requests_user", "user_id", "requested_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    request_type: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="requested")
    requested_at: Mapped[dt.datetime] = mapped_column(nullable=False, server_default=text("now()"))
    completed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class UserReport(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "user_reports"
    __table_args__ = (
        CheckConstraint(
            "NOT (job_id IS NOT NULL AND assignment_id IS NOT NULL)",
            name="at_most_one_scope",
        ),
        enum_check(UserReportStatus, column="status", name="status_valid"),
        Index("ix_user_reports_status_created", "status", "created_at"),
        Index("ix_user_reports_subject", "subject_user_id", "status"),
        Index("ix_user_reports_reporter", "reporter_user_id", "created_at"),
    )

    reporter_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    subject_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=True
    )
    assignment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("booking_assignments.id", ondelete="RESTRICT"), nullable=True
    )
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    # 0011_safety_report_urgency (E-14): server-derived at acceptance; drives
    # immediate support routing and exclusion from the ordinary daily quota.
    urgent: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment="Server-derived E-14 urgency at acceptance; drives immediate support routing.",
    )
    evidence: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="open")
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class UserBlock(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "user_blocks"
    __table_args__ = (
        CheckConstraint("blocker_user_id <> subject_user_id", name="no_self_block"),
        CheckConstraint(
            "unblocked_at IS NULL OR unblocked_at >= created_at", name="unblocked_after_created"
        ),
        Index(
            "uq_user_blocks_active_pair",
            "blocker_user_id",
            "subject_user_id",
            unique=True,
            postgresql_where=text("unblocked_at IS NULL"),
        ),
        Index("ix_user_blocks_subject", "subject_user_id", "unblocked_at"),
    )

    blocker_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    subject_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    blocked_at: Mapped[dt.datetime] = mapped_column(nullable=False, server_default=text("now()"))
    unblocked_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class AISuggestion(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "ai_suggestions"
    __table_args__ = (
        CheckConstraint("latency_ms IS NULL OR latency_ms >= 0", name="latency_nonnegative"),
        CheckConstraint(
            "cost_estimate_paise IS NULL OR cost_estimate_paise >= 0", name="cost_nonnegative"
        ),
        enum_check(AIFeature, column="feature", name="feature_valid"),
        Index("ix_ai_suggestions_feature_created", "feature", "created_at"),
        Index("ix_ai_suggestions_user_created", "user_id", "created_at"),
    )

    feature: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    input_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    output: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_estimate_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    accepted: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    user_correction: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


__all__ = [
    "AISuggestion",
    "AuditLog",
    "DataRequest",
    "HonourAppeal",
    "HonourEvent",
    "Notification",
    "NotificationDelivery",
    "NotificationPreference",
    "OutboxEvent",
    "RiskFlag",
    "ScheduledAction",
    "UserBlock",
    "UserReport",
]
