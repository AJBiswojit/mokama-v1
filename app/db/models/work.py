"""Daily and hourly work, attendance, consented wage proposals and events."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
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
    SessionStatus,
    WageProposalKind,
    WageProposalStatus,
    WorkActor,
    WorkFinishRequestStatus,
    WorkPaymentState,
    WorkStatus,
    enum_check,
)


class WorkDay(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "work_days"
    __table_args__ = (
        ForeignKeyConstraint(
            ["assignment_id", "job_id"],
            ["booking_assignments.id", "booking_assignments.job_id"],
            name="assignment_job",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("assignment_id", "work_date"),
        UniqueConstraint("id", "assignment_id"),
        CheckConstraint("agreed_wage_paise > 0", name="agreed_wage_positive"),
        CheckConstraint("agreed_wage_paise + wage_adjustment_paise >= 0", name="due_nonnegative"),
        CheckConstraint(
            "status <> 'NO_SHOW' OR no_show_declared_at IS NOT NULL",
            name="no_show_declared_coherent",
        ),
        CheckConstraint("scheduled_end_at > scheduled_start_at", name="schedule_positive"),
        enum_check(WorkStatus, column="status", name="status_valid"),
        enum_check(WorkPaymentState, column="payment_state", name="payment_state_valid"),
        enum_check(WorkActor, column="arrival_confirmed_by", name="arrival_confirmed_by_valid"),
        enum_check(WorkActor, column="approved_by", name="approved_by_valid"),
        Index("ix_work_days_assignment_status", "assignment_id", "status"),
        Index("ix_work_days_date_status", "work_date", "status"),
        Index("ix_work_days_payment_state", "payment_state"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    job_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    work_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    scheduled_start_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    scheduled_end_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    agreed_wage_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, server_default="SCHEDULED")
    payment_state: Mapped[str] = mapped_column(String(32), nullable=False, server_default="NOT_DUE")
    #: Authoritative final-settlement instant (Prompt 17 complaint window);
    #: written once by the settlement mirror, never derived from updated_at.
    payment_settled_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    worker_arrived_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    arrival_confirmed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    arrival_confirmed_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    worker_notified_absence: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    work_finished_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    approved_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    wage_adjustment_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    completion_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    response_overdue: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    #: Server instant a NO_SHOW was declared (Prompt 15). Required by CHECK
    #: whenever status is NO_SHOW; anchors the employer decision window.
    no_show_declared_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class HourlySession(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "hourly_sessions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["assignment_id", "job_id"],
            ["booking_assignments.id", "booking_assignments.job_id"],
            name="assignment_job",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("assignment_id"),
        UniqueConstraint("id", "assignment_id"),
        CheckConstraint("scheduled_end_at > scheduled_start_at", name="schedule_positive"),
        CheckConstraint("max_minutes > 0", name="max_minutes_positive"),
        CheckConstraint("rate_per_hour_paise > 0", name="rate_per_hour_positive"),
        CheckConstraint(
            "worked_minutes IS NULL OR worked_minutes >= 0", name="worked_minutes_nonnegative"
        ),
        CheckConstraint(
            "approved_minutes IS NULL OR approved_minutes >= 0", name="approved_minutes_nonnegative"
        ),
        CheckConstraint("computed_amount_paise >= 0", name="computed_amount_nonnegative"),
        CheckConstraint(
            "computed_amount_paise + wage_adjustment_paise >= 0", name="due_nonnegative"
        ),
        CheckConstraint(
            "final_amount_paise IS NULL OR final_amount_paise >= 0", name="final_amount_nonnegative"
        ),
        enum_check(SessionStatus, column="status", name="status_valid"),
        enum_check(WorkPaymentState, column="payment_state", name="payment_state_valid"),
        enum_check(WorkActor, column="clock_in_confirmed_by", name="clock_in_confirmed_by_valid"),
        enum_check(WorkActor, column="approved_by", name="approved_by_valid"),
        CheckConstraint(
            "status <> 'NO_SHOW' OR no_show_declared_at IS NOT NULL",
            name="no_show_declared_coherent",
        ),
        CheckConstraint(
            "worked_minutes IS NULL OR clock_out_at IS NOT NULL",
            name="worked_requires_clock_out",
        ),
        CheckConstraint(
            "payable_minutes IS NULL "
            "OR (payable_minutes >= 0 "
            "    AND (worked_minutes IS NULL OR payable_minutes <= worked_minutes))",
            name="payable_within_worked",
        ),
        CheckConstraint(
            "approved_minutes IS NULL "
            "OR (approved_minutes <= max_minutes "
            "    AND (payable_minutes IS NULL OR approved_minutes <= payable_minutes)"
            "    AND (worked_minutes IS NULL OR approved_minutes <= worked_minutes))",
            name="approved_within_bounds",
        ),
        CheckConstraint(
            "approved_additional_minutes IS NULL OR approved_additional_minutes >= 0",
            name="approved_additional_nonnegative",
        ),
        Index("ix_hourly_sessions_assignment_status", "assignment_id", "status"),
        Index("ix_hourly_sessions_schedule", "scheduled_start_at", "status"),
        Index("ix_hourly_sessions_payment_state", "payment_state"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    job_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    work_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    scheduled_start_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    scheduled_end_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, server_default="SCHEDULED")
    payment_state: Mapped[str] = mapped_column(String(32), nullable=False, server_default="NOT_DUE")
    #: Authoritative final-settlement instant (Prompt 17 complaint window);
    #: written once by the settlement mirror, never derived from updated_at.
    payment_settled_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    on_the_way_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    clock_in_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    clock_in_confirmed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    clock_in_confirmed_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    clock_out_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    max_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    worked_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rate_per_hour_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    computed_amount_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    approved_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    final_amount_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    wage_adjustment_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    approved_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    completion_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    response_overdue: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    #: O3A ordinary payable minutes: max(scheduled_start, clock_in) -> clock_out.
    payable_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: O7A legitimate additional minutes, kept independent of the contracted max.
    approved_additional_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Server instant a NO_SHOW was declared (Prompt 16, mirrors work_days).
    no_show_declared_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class WorkDayEvent(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "work_day_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["work_day_id", "assignment_id"],
            ["work_days.id", "work_days.assignment_id"],
            name="work_day_assignment",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("event_key"),
        enum_check(WorkStatus, column="before_status", name="before_status_valid"),
        enum_check(WorkStatus, column="after_status", name="after_status_valid"),
        enum_check(WorkActor, column="actor_type", name="actor_type_valid"),
        Index("ix_work_day_events_work_day_created", "work_day_id", "created_at"),
        Index("ix_work_day_events_assignment", "assignment_id"),
    )

    work_day_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    event_key: Mapped[str] = mapped_column(String(255), nullable=False)
    before_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    after_status: Mapped[str] = mapped_column(String(24), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class HourlySessionEvent(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "hourly_session_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id", "assignment_id"],
            ["hourly_sessions.id", "hourly_sessions.assignment_id"],
            name="session_assignment",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("event_key"),
        enum_check(SessionStatus, column="before_status", name="before_status_valid"),
        enum_check(SessionStatus, column="after_status", name="after_status_valid"),
        enum_check(WorkActor, column="actor_type", name="actor_type_valid"),
        Index("ix_hourly_session_events_session_created", "session_id", "created_at"),
        Index("ix_hourly_session_events_assignment", "assignment_id"),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    event_key: Mapped[str] = mapped_column(String(255), nullable=False)
    before_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    after_status: Mapped[str] = mapped_column(String(24), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: O2A strict, allowlisted structured provenance (never free text only).
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


class WageProposal(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "wage_proposals"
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
        CheckConstraint("num_nonnulls(work_day_id, session_id) = 1", name="exactly_one_work_unit"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        enum_check(WageProposalKind, column="kind", name="kind_valid"),
        enum_check(WageProposalStatus, column="status", name="status_valid"),
        Index(
            "uq_wage_proposals_one_pending_day",
            "work_day_id",
            unique=True,
            postgresql_where=text("status = 'PENDING' AND work_day_id IS NOT NULL"),
        ),
        Index(
            "uq_wage_proposals_one_pending_session",
            "session_id",
            unique=True,
            postgresql_where=text("status = 'PENDING' AND session_id IS NOT NULL"),
        ),
        Index("ix_wage_proposals_status_expiry", "status", "expires_at"),
        Index("ix_wage_proposals_assignment", "assignment_id"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    work_day_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    session_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    proposed_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="PENDING")
    expires_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    responded_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    responded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )


class WorkFinishRequest(UUIDPrimaryKey, Timestamped, Base):
    """One mutual early-finish request for a daily unit (Prompt 15).

    The worker requests inside the finish window ``[end - 60m, end)``; the
    employer accepts (which alone finishes the day and starts the approval
    clock) or rejects. Silence never decides, and a still-pending request is
    superseded when the worker later completes the day normally. At most one
    ``PENDING`` request exists per work day (partial unique index), mirroring
    the wage-proposal invariant. Hourly sessions belong to Prompt 16 and are
    deliberately not representable here yet.
    """

    __tablename__ = "work_finish_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["work_day_id", "assignment_id"],
            ["work_days.id", "work_days.assignment_id"],
            name="work_day_assignment",
            ondelete="RESTRICT",
        ),
        enum_check(WorkFinishRequestStatus, column="status", name="status_valid"),
        CheckConstraint(
            "(status = 'PENDING' AND decided_at IS NULL AND decided_by IS NULL) "
            "OR (status <> 'PENDING' AND decided_at IS NOT NULL)",
            name="decision_coherent",
        ),
        Index(
            "uq_work_finish_requests_one_pending_day",
            "work_day_id",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index("ix_work_finish_requests_day", "work_day_id", "requested_at"),
        Index("ix_work_finish_requests_assignment", "assignment_id"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    work_day_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    requested_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="PENDING")
    requested_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    decided_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )


class ArrivalCheck(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "arrival_checks"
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
        CheckConstraint("num_nonnulls(work_day_id, session_id) = 1", name="exactly_one_work_unit"),
        CheckConstraint("distance_m >= 0", name="distance_nonnegative"),
        Index("ix_arrival_checks_assignment", "assignment_id"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    work_day_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    session_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    distance_m: Mapped[int] = mapped_column(Integer, nullable=False)
    within_radius: Mapped[bool] = mapped_column(Boolean, nullable=False)
    captured_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    result_evidence: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


__all__ = [
    "ArrivalCheck",
    "HourlySession",
    "HourlySessionEvent",
    "WageProposal",
    "WorkDay",
    "WorkDayEvent",
]


class HourlyAdditionalWorkAuthorization(UUIDPrimaryKey, Timestamped, Base):
    """One durable occurrence-specific additional-hours authorization (O6).

    Additional hours are distinct from bonuses: each authorization has its own
    identity, its own rate snapshot and its own top-up tranche occurrence key
    ``topup:overage:{session_id}:{authorization_id}`` so multiple independent
    increments can never collapse into one financial effect.
    """

    __tablename__ = "hourly_additional_work_authorizations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id", "assignment_id"],
            ["hourly_sessions.id", "hourly_sessions.assignment_id"],
            name="session_assignment",
            ondelete="RESTRICT",
        ),
        CheckConstraint("authorized_minutes > 0", name="minutes_positive"),
        CheckConstraint("rate_per_hour_paise > 0", name="rate_positive"),
        CheckConstraint(
            "status IN ('PENDING_FUNDING', 'FUNDED', 'RELEASED', 'CANCELLED')",
            name="status_valid",
        ),
        Index("ix_hourly_additional_authorizations_session", "session_id", "status"),
        Index("ix_hourly_additional_authorizations_assignment", "assignment_id"),
        # One authorization owns exactly one top-up occurrence.
        Index(
            "uq_hourly_additional_authorizations_tranche",
            "tranche_id",
            unique=True,
            postgresql_where=text("tranche_id IS NOT NULL"),
        ),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    authorized_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    rate_per_hour_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    authorized_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default="PENDING_FUNDING"
    )
    tranche_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class HourlyAttendanceCorrection(UUIDPrimaryKey, Timestamped, Base):
    """A worker-reported attendance correction awaiting support review (O4A).

    Reports are append-only evidence: they never rewrite an authoritative
    timestamp. Contested adjudication belongs to Prompt 17.
    """

    __tablename__ = "hourly_attendance_corrections"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id", "assignment_id"],
            ["hourly_sessions.id", "hourly_sessions.assignment_id"],
            name="session_assignment",
            ondelete="RESTRICT",
        ),
        CheckConstraint("kind IN ('CLOCK_IN', 'CLOCK_OUT')", name="kind_valid"),
        CheckConstraint("status IN ('PENDING', 'ACCEPTED', 'REJECTED')", name="status_valid"),
        CheckConstraint(
            "(status = 'PENDING' AND resolved_at IS NULL) "
            "OR (status <> 'PENDING' AND resolved_at IS NOT NULL)",
            name="resolution_coherent",
        ),
        Index(
            "uq_hourly_attendance_corrections_one_pending",
            "session_id",
            "kind",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index("ix_hourly_attendance_corrections_assignment", "assignment_id"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    reported_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    reported_event_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="PENDING")
    resolved_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class HourlyAttendanceFinding(UUIDPrimaryKey, CreatedAt, Base):
    """Append-only adjudicated attendance for one hourly session (0012).

    A qualifying determination establishes trusted arrival for the D-16-O guarantee. It is
    not a clock-in, a wage or a settlement. Rows are guarded against UPDATE and DELETE.
    """

    __tablename__ = "hourly_attendance_findings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id"],
            ["hourly_sessions.id"],
            name="hourly_attendance_findings_session",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["assignment_id"],
            ["booking_assignments.id"],
            name="hourly_attendance_findings_assignment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["dispute_id"],
            ["disputes.id"],
            name="hourly_attendance_findings_dispute",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["approval_id"],
            ["admin_action_approvals.id"],
            name="hourly_attendance_findings_approval",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["maker_admin_id"],
            ["admin_users.id"],
            name="hourly_attendance_findings_maker",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["checker_admin_id"],
            ["admin_users.id"],
            name="hourly_attendance_findings_checker",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("session_id", name="uq_hourly_attendance_findings_session"),
        UniqueConstraint("approval_id", name="uq_hourly_attendance_findings_approval"),
        UniqueConstraint("idempotency_key", name="uq_hourly_attendance_findings_idem"),
        CheckConstraint(
            "determination IN ('QUALIFYING_ARRIVAL', 'NOT_ESTABLISHED')",
            name="determination_valid",
        ),
        CheckConstraint(
            "(determination = 'QUALIFYING_ARRIVAL') = (qualifying_arrival_at IS NOT NULL)",
            name="arrival_matches_determination",
        ),
        CheckConstraint(
            "money_effect IN ('none_negative', 'none_not_cancelled', 'held_protected_floor', "
            "'record_only_topup', 'none_settled_review')",
            name="money_effect_valid",
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_refs) = 'array' AND jsonb_array_length(evidence_refs) >= 1",
            name="evidence_refs_present",
        ),
        CheckConstraint("length(btrim(reason)) BETWEEN 1 AND 2000", name="reason_bounded"),
        CheckConstraint("maker_admin_id <> checker_admin_id", name="maker_not_checker"),
        CheckConstraint("executed_at >= decided_at", name="decision_order"),
        Index("ix_hourly_attendance_findings_assignment", "assignment_id"),
        {
            "comment": (
                "Append-only adjudicated attendance for hourly sessions. "
                "Not a clock-in, wage or settlement."
            )
        },
    )

    session_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    dispute_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    approval_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    determination: Mapped[str] = mapped_column(String(32), nullable=False)
    qualifying_arrival_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    evidence_refs: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    evidence_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    material_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    policy_provenance: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    money_effect: Mapped[str] = mapped_column(String(40), nullable=False)
    maker_admin_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    checker_admin_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    decided_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    executed_at: Mapped[dt.datetime] = mapped_column(nullable=False)
