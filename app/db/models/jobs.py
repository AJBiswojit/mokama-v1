"""Listings, requests, immutable assignments and active time reservations."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Double,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSTZRANGE, ExcludeConstraint
from sqlalchemy.dialects.postgresql.ranges import Range
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.models.common import CreatedAt, Timestamped, UUIDPrimaryKey
from app.db.models.enums import (
    AssignmentStatus,
    FundingPlan,
    InterestStatus,
    JobRequestStatus,
    JobStatus,
    JobType,
    MatchTier,
    PaymentMode,
    PaymentProvider,
    RequestSource,
    WorkActor,
    enum_check,
)


class Job(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("code"),
        UniqueConstraint("id", "employer_id"),
        UniqueConstraint("id", "employer_id", "employer_profile_id"),
        ForeignKeyConstraint(
            ["employer_profile_id", "employer_id"],
            ["employer_profiles.id", "employer_profiles.user_id"],
            name="employer_profile_owner",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["district_id", "state_id"],
            ["districts.id", "districts.state_id"],
            name="district_state",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["block_id", "district_id"],
            ["blocks.id", "blocks.district_id"],
            name="block_district",
            ondelete="RESTRICT",
        ),
        CheckConstraint("end_date >= start_date", name="employment_dates_ordered"),
        CheckConstraint(
            "shift_end_time IS NOT NULL AND shift_end_time > start_time", name="day_shift_same_date"
        ),
        CheckConstraint("workers_needed = 1", name="single_worker_v1"),
        CheckConstraint(
            "(job_type = 'per_day' AND wage_per_day_paise > 0 AND rate_per_hour_paise IS NULL "
            "AND max_hours IS NULL AND days_count > 0) OR "
            "(job_type = 'per_hour' AND rate_per_hour_paise > 0 AND max_hours > 0 "
            "AND wage_per_day_paise IS NULL AND days_count IS NULL)",
            name="pay_terms_match_job_type",
        ),
        CheckConstraint(
            "max_hours IS NULL OR max_hours <= "
            "(extract(epoch from (shift_end_time - start_time)) / 3600.0)",
            name="hourly_duration_within_day",
        ),
        CheckConstraint("version > 0", name="version_positive"),
        CheckConstraint(
            "job_type <> 'per_day' OR days_count = (end_date - start_date + 1)",
            name="days_count_matches_span",
        ),
        CheckConstraint(
            "cancelled_by IS NULL OR cancelled_by IN ('worker', 'employer', 'admin', 'system')",
            name="cancelled_by_valid",
        ),
        CheckConstraint(
            "(site_latitude IS NULL AND site_longitude IS NULL) "
            "OR (site_latitude IS NOT NULL AND site_longitude IS NOT NULL)",
            name="site_coordinates_pair",
        ),
        CheckConstraint(
            "site_latitude IS NULL OR site_latitude BETWEEN -90 AND 90",
            name="site_latitude_range",
        ),
        CheckConstraint(
            "site_longitude IS NULL OR site_longitude BETWEEN -180 AND 180",
            name="site_longitude_range",
        ),
        enum_check(JobType, column="job_type", name="job_type_valid"),
        enum_check(JobStatus, column="status", name="status_valid"),
        enum_check(FundingPlan, column="funding_plan", name="funding_plan_valid"),
        Index("ix_jobs_status_district_trade", "status", "district_id", "trade_id"),
        Index("ix_jobs_employer_status", "employer_id", "status"),
        Index("ix_jobs_start_date", "start_date"),
        Index("ix_jobs_visibility_expiry", "visibility_expires_at"),
        Index("ix_jobs_employer_created", "employer_id", "created_at", "id"),
    )

    code: Mapped[str] = mapped_column(String(32), nullable=False)
    employer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    employer_profile_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    trade_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trades.id", ondelete="RESTRICT"), nullable=False
    )
    job_type: Mapped[str] = mapped_column(String(16), nullable=False)
    start_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    end_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    start_time: Mapped[dt.time] = mapped_column(Time(timezone=False), nullable=False)
    shift_end_time: Mapped[dt.time] = mapped_column(Time(timezone=False), nullable=False)
    time_zone: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default="Asia/Kolkata"
    )
    wage_per_day_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    days_count: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    rate_per_hour_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    max_hours: Mapped[Decimal | None] = mapped_column(Numeric(4, 1), nullable=True)
    state_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("states.id", ondelete="RESTRICT"), nullable=False
    )
    district_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    block_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    address_text: Mapped[str] = mapped_column(Text, nullable=False)
    pincode: Mapped[str | None] = mapped_column(String(6), nullable=True)
    workers_needed: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    status: Mapped[str] = mapped_column(String(40), nullable=False, server_default="OPEN")
    cancelled_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancelled_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    funding_plan: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default="full_upfront"
    )
    #: Authoritative *qualifying* activity instant (Part E2 idle expiry).
    #: Only substantive authorized employer edits refresh it.
    last_activity_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    #: Optional employer-asserted job-site coordinates for the Prompt 15
    #: arrival location check (owner decision C2). Allowlist-protected: no API
    #: schema, snapshot or projection exposes them; raw worker coordinates are
    #: never persisted anywhere.
    site_latitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    site_longitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    is_hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    visibility_expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")


class JobStatusEvent(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "job_status_events"
    __table_args__ = (
        enum_check(JobStatus, column="from_status", name="from_status_valid"),
        enum_check(JobStatus, column="to_status", name="to_status_valid"),
        enum_check(WorkActor, column="actor_type", name="actor_type_valid"),
        Index("ix_job_status_events_job_created", "job_id", "created_at"),
        Index("ix_job_status_events_actor", "actor_type", "actor_id"),
        Index(
            "uq_job_status_events_occurrence_key",
            "occurrence_key",
            unique=True,
            postgresql_where=text("occurrence_key IS NOT NULL"),
        ),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False
    )
    from_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    to_status: Mapped[str] = mapped_column(String(40), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Durable occurrence identity of the authorized business operation.
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    occurrence_key: Mapped[str | None] = mapped_column(String(200), nullable=True)


class JobRequest(UUIDPrimaryKey, Timestamped, Base):
    """One employer solicitation of one worker for one listing (Prompt 12).

    ``UNIQUE (job_id, worker_id)`` is the durable relationship identity: a worker
    is solicited for a given listing exactly once, so a terminal request is never
    silently reopened. The partial unique index on ``job_id`` where the status is
    ``PENDING`` is the single-outstanding-offer rule. Neither is relaxed by the
    HTTP idempotency window, which is a separate, expiring replay mechanism.

    ``offer_snapshot``/``payment_mode``/``offer_version`` are the authoritative
    *offered* terms captured at creation (D-12-01). Acceptance copies them into
    ``booking_assignments.terms_snapshot`` unchanged; a later settings or
    environment change therefore cannot rewrite what the worker accepted.
    """

    __tablename__ = "job_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["job_id", "employer_id"],
            ["jobs.id", "jobs.employer_id"],
            name="job_employer",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("job_id", "worker_id"),
        enum_check(JobRequestStatus, column="status", name="status_valid"),
        enum_check(RequestSource, column="source", name="source_valid"),
        CheckConstraint(
            "offer_snapshot IS NULL OR jsonb_typeof(offer_snapshot) = 'object'",
            name="offer_snapshot_object",
        ),
        CheckConstraint(
            "payment_mode IS NULL OR payment_mode IN ('ESCROW', 'RECORD_ONLY')",
            name="payment_mode_valid",
        ),
        CheckConstraint(
            "offer_version IS NULL OR offer_version > 0",
            name="offer_version_positive",
        ),
        CheckConstraint(
            "(offer_snapshot IS NULL AND payment_mode IS NULL AND offer_version IS NULL) OR "
            "(offer_snapshot IS NOT NULL AND payment_mode IS NOT NULL "
            "AND offer_version IS NOT NULL)",
            name="offer_provenance_complete",
        ),
        Index(
            "uq_job_requests_pending_job",
            "job_id",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index("ix_job_requests_worker_status_expiry", "worker_id", "status", "expires_at"),
        Index("ix_job_requests_employer_status", "employer_id", "status"),
        Index(
            "ix_job_requests_worker_responded_at",
            "worker_id",
            "responded_at",
            postgresql_where=text("responded_at IS NOT NULL"),
        ),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    employer_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="PENDING")
    sent_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    expires_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    responded_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    response_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String(24), nullable=False)
    #: Immutable offered employment terms (see :mod:`app.modules.requests.offers`).
    offer_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: The payment arrangement disclosed with the offer; immutable once written.
    payment_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: ``jobs.version`` the offer was captured against.
    offer_version: Mapped[int | None] = mapped_column(Integer, nullable=True)


class MatchBlast(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "match_blasts"
    __table_args__ = (
        UniqueConstraint("job_id", "worker_id"),
        enum_check(MatchTier, column="tier", name="tier_valid"),
        Index("ix_match_blasts_worker_sent", "worker_id", "sent_at"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False
    )
    worker_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    sent_at: Mapped[dt.datetime] = mapped_column(nullable=False)


class JobInterest(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "job_interests"
    __table_args__ = (
        UniqueConstraint("job_id", "worker_id"),
        enum_check(InterestStatus, column="status", name="status_valid"),
        Index("ix_job_interests_job_status", "job_id", "status"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False
    )
    worker_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="ACTIVE")


class JobInterestEvent(UUIDPrimaryKey, CreatedAt, Base):
    """Append-only interest transition history (Prompt 11).

    The ``UNIQUE (job_id, worker_id)`` relationship row cannot represent a
    second activation: reactivating a ``WITHDRAWN`` interest would overwrite the
    only timestamp a quota count could use. This history records every status
    transition once, so the durable activation accounting (daily interest cap)
    and the notification-batch window derive from occurrences, not from the
    mutable current state. Runtime privileges are SELECT/INSERT only, matching
    the append-only history contract of ``job_status_events``.
    """

    __tablename__ = "job_interest_events"
    __table_args__ = (
        CheckConstraint(
            "from_status IS NULL OR from_status IN ('ACTIVE', 'WITHDRAWN', 'REQUESTED')",
            name="from_status_valid_or_null",
        ),
        enum_check(InterestStatus, column="to_status", name="to_status_valid"),
        CheckConstraint("from_status IS DISTINCT FROM to_status", name="transition_changes_status"),
        Index("ix_job_interest_events_worker_time", "worker_id", "created_at"),
        Index("ix_job_interest_events_job_time", "job_id", "created_at"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False
    )
    worker_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    from_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    to_status: Mapped[str] = mapped_column(String(16), nullable=False)
    #: ``created_at`` (CreatedAt mixin) is the business occurrence time, always
    #: set explicitly from the injectable Clock by the writing service, exactly
    #: like ``job_status_events``.


class BookingAssignment(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "booking_assignments"
    __table_args__ = (
        UniqueConstraint("id", "job_id"),
        UniqueConstraint("id", "payment_mode"),
        UniqueConstraint("id", "worker_id"),
        UniqueConstraint("id", "employer_id"),
        UniqueConstraint("id", "job_id", "worker_id", "employer_id"),
        ForeignKeyConstraint(
            ["job_id", "employer_id"],
            ["jobs.id", "jobs.employer_id"],
            name="job_employer",
            ondelete="RESTRICT",
        ),
        CheckConstraint("jsonb_typeof(terms_snapshot) = 'object'", name="terms_snapshot_object"),
        CheckConstraint("snapshot_version > 0", name="snapshot_version_positive"),
        CheckConstraint("booking_deadline > accepted_at", name="deadline_after_acceptance"),
        enum_check(AssignmentStatus, column="status", name="status_valid"),
        enum_check(PaymentMode, column="payment_mode", name="payment_mode_valid"),
        enum_check(PaymentProvider, column="provider", name="provider_valid"),
        CheckConstraint(
            "(payment_mode = 'ESCROW' AND provider IS NOT NULL) OR "
            "(payment_mode = 'RECORD_ONLY' AND provider IS NULL)",
            name="payment_mode_provider_consistent",
        ),
        Index(
            "uq_booking_assignments_active_job",
            "job_id",
            unique=True,
            postgresql_where=text(
                "status IN ('accepted_awaiting_funding', 'booked', 'in_progress')"
            ),
        ),
        Index("ix_booking_assignments_worker_status", "worker_id", "status"),
        Index("ix_booking_assignments_employer_status", "employer_id", "status"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    employer_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(40), nullable=False, server_default="accepted_awaiting_funding"
    )
    payment_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(24), nullable=True)
    terms_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    provider_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    snapshot_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    accepted_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    booking_deadline: Mapped[dt.datetime] = mapped_column(nullable=False)
    ended_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class BookingReservation(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "booking_reservations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["assignment_id", "worker_id"],
            ["booking_assignments.id", "booking_assignments.worker_id"],
            name="assignment_worker",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("assignment_id", "slot_no"),
        CheckConstraint(
            "NOT isempty(slot) AND NOT lower_inf(slot) AND NOT upper_inf(slot) "
            "AND lower_inc(slot) AND NOT upper_inc(slot) AND lower(slot) < upper(slot)",
            name="finite_nonempty_half_open_slot",
        ),
        CheckConstraint("slot_no >= 0", name="slot_no_nonnegative"),
        ExcludeConstraint(
            ("worker_id", "="),
            ("slot", "&&"),
            where=text("active IS TRUE"),
            using="gist",
            name="worker_active_slot_no_overlap",
        ),
        Index("ix_booking_reservations_assignment_active", "assignment_id", "active"),
        Index("ix_booking_reservations_worker", "worker_id"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    worker_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    slot_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    slot: Mapped[Range[dt.datetime]] = mapped_column(TSTZRANGE, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))


__all__ = [
    "BookingAssignment",
    "BookingReservation",
    "Job",
    "JobInterest",
    "JobRequest",
    "JobStatusEvent",
    "MatchBlast",
]
