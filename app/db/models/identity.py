"""Identity, role, profile, verification, consent and account-recovery tables."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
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
from sqlalchemy.dialects.postgresql import ARRAY, CITEXT, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.models.common import CreatedAt, Timestamped, UUIDPrimaryKey, positive_smallint
from app.db.models.enums import (
    AccountStatus,
    AdminActionState,
    AdminRole,
    AdminStatus,
    ApprovalState,
    ConsentType,
    EmployerType,
    FilePurpose,
    PhoneChangeState,
    ReviewStatus,
    RoleStatus,
    ScanStatus,
    UserRole,
    VerificationDocumentType,
    enum_check,
)


class User(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("phone_e164 ~ '^\\+91[0-9]{10}$'", name="phone_e164_india"),
        CheckConstraint("pin_failed_count >= 0", name="pin_failed_count_nonnegative"),
        enum_check(AccountStatus, column="status", name="status_valid"),
        enum_check(UserRole, column="preferred_role", name="preferred_role_valid"),
        CheckConstraint("language IN ('en', 'hi', 'or')", name="language_valid"),
        CheckConstraint(
            "adult_eligibility_status IN ('unknown', 'self_declared', 'independently_verified')",
            name="adult_eligibility_status_valid",
        ),
        Index("ix_users_status", "status"),
        Index("ix_users_deleted_at", "deleted_at"),
    )

    phone_e164: Mapped[str] = mapped_column(String(16), nullable=False, unique=True)
    phone_verified_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    email: Mapped[str | None] = mapped_column(CITEXT(), nullable=True, unique=True)
    email_verified_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    language: Mapped[str] = mapped_column(String(2), nullable=False, server_default="en")
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="phone_verified")
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    status_changed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    status_changed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    preferred_role: Mapped[str | None] = mapped_column(String(16), nullable=True)
    pin_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    pin_failed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    pin_locked_until: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    pin_recovery_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    notification_stream_seq: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    last_login_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    date_of_birth: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    #: Independent verification only; self-declared DOB never sets this marker.
    adult_verified_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    adult_eligibility_status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="unknown"
    )
    adult_eligibility_updated_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    deleted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class UserRoleAssignment(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "user_roles"
    __table_args__ = (
        UniqueConstraint("user_id", "role"),
        UniqueConstraint("id", "user_id", "role"),
        enum_check(UserRole, column="role", name="role_valid"),
        enum_check(RoleStatus, column="role_status", name="role_status_valid"),
        Index("ix_user_roles_user_role_status", "user_id", "role_status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    role_status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default="incomplete"
    )


class File(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "files"
    __table_args__ = (
        UniqueConstraint("id", "owner_user_id"),
        ForeignKeyConstraint(
            ["recovery_request_id", "owner_user_id"],
            ["phone_change_requests.id", "phone_change_requests.user_id"],
            name="recovery_request_owner",
            ondelete="RESTRICT",
        ),
        CheckConstraint("size_bytes > 0", name="size_positive"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256_hex"),
        enum_check(FilePurpose, column="purpose", name="purpose_valid"),
        enum_check(ScanStatus, column="scanned_status", name="scanned_status_valid"),
        Index("ix_files_owner_user_id", "owner_user_id"),
        Index("ix_files_scan_status", "scanned_status"),
    )

    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    recovery_request_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    content_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    is_private: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    scanned_status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="pending"
    )
    #: Staging objects are never exposed; final objects have server-generated immutable keys.
    staging_storage_key: Mapped[str | None] = mapped_column(String(512), nullable=True, unique=True)
    sanitized_storage_key: Mapped[str | None] = mapped_column(
        String(512), nullable=True, unique=True
    )
    upload_expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    scan_completed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    scan_engine: Mapped[str | None] = mapped_column(String(64), nullable=True)
    scan_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    storage_version_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    deleted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class WorkerProfile(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "worker_profiles"
    __table_args__ = (
        UniqueConstraint("user_id"),
        UniqueConstraint("id", "user_id"),
        ForeignKeyConstraint(
            ["photo_file_id", "user_id"],
            ["files.id", "files.owner_user_id"],
            name="photo_file_owner",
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
        CheckConstraint("experience_years >= 0", name="experience_nonnegative"),
        CheckConstraint("honour_score BETWEEN 0 AND 100", name="honour_score_range"),
        CheckConstraint("verification_level BETWEEN 0 AND 2", name="verification_level_range"),
        CheckConstraint(
            "profile_completeness BETWEEN 0 AND 100", name="profile_completeness_range"
        ),
        positive_smallint("jobs_completed", name="jobs_completed_nonnegative"),
        positive_smallint("no_shows", name="no_shows_nonnegative"),
        positive_smallint("no_responses", name="no_responses_nonnegative"),
        Index("ix_worker_profiles_district_availability", "district_id", "is_available"),
        Index("ix_worker_profiles_block_availability", "block_id", "is_available"),
        Index("ix_worker_profiles_honour_score", "honour_score"),
        Index("ix_worker_profiles_pincode", "pincode"),
        Index("ix_worker_profiles_available_updated", "available_updated_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    full_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    gender: Mapped[str | None] = mapped_column(String(32), nullable=True)
    photo_file_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    experience_years: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    state_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("states.id", ondelete="RESTRICT"), nullable=True
    )
    district_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    block_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    locality_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    pincode: Mapped[str | None] = mapped_column(String(6), nullable=True)
    is_available: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    available_updated_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    honour_score: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="50")
    honour_label: Mapped[str] = mapped_column(String(32), nullable=False, server_default="Average")
    jobs_completed: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    no_shows: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    no_responses: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    avg_response_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    verification_level: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default="0"
    )
    profile_completeness: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default="0"
    )
    deleted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class WorkerTrade(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "worker_trades"
    __table_args__ = (
        UniqueConstraint("worker_id", "trade_id"),
        Index(
            "uq_worker_trades_one_primary",
            "worker_id",
            unique=True,
            postgresql_where=text("is_primary IS TRUE"),
        ),
        Index("ix_worker_trades_trade_id", "trade_id"),
    )

    worker_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("worker_profiles.id", ondelete="RESTRICT"), nullable=False
    )
    trade_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trades.id", ondelete="RESTRICT"), nullable=False
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))


class EmployerProfile(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "employer_profiles"
    __table_args__ = (
        UniqueConstraint("user_id"),
        UniqueConstraint("id", "user_id"),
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
        ForeignKeyConstraint(
            ["category_id"], ["employer_categories.id"], name="category", ondelete="RESTRICT"
        ),
        CheckConstraint("honour_score BETWEEN 0 AND 100", name="honour_score_range"),
        CheckConstraint("verification_level BETWEEN 0 AND 2", name="verification_level_range"),
        positive_smallint("jobs_posted", name="jobs_posted_nonnegative"),
        positive_smallint("jobs_completed", name="jobs_completed_nonnegative"),
        positive_smallint("late_fundings", name="late_fundings_nonnegative"),
        enum_check(EmployerType, column="employer_type", name="employer_type_valid"),
        Index("ix_employer_profiles_district", "district_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    employer_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    contact_person_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    contact_person_role: Mapped[str | None] = mapped_column(String(120), nullable=True)
    category_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    state_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("states.id", ondelete="RESTRICT"), nullable=True
    )
    district_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    block_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    pincode: Mapped[str | None] = mapped_column(String(6), nullable=True)
    address_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    gst_number: Mapped[str | None] = mapped_column(String(32), nullable=True)
    gst_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    labour_licence_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    honour_score: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="50")
    honour_label: Mapped[str] = mapped_column(String(32), nullable=False, server_default="Average")
    jobs_posted: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    jobs_completed: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    late_fundings: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    avg_approval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    verification_level: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default="0"
    )
    deleted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class VerificationDocument(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "verification_documents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["file_id", "user_id"],
            ["files.id", "files.owner_user_id"],
            name="file_owner",
            ondelete="RESTRICT",
        ),
        enum_check(UserRole, column="role", name="role_valid"),
        enum_check(VerificationDocumentType, column="doc_type", name="doc_type_valid"),
        enum_check(ReviewStatus, column="status", name="status_valid"),
        Index("ix_verification_documents_user_status", "user_id", "status"),
        Index("ix_verification_documents_reviewed_by", "reviewed_by"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    doc_type: Mapped[str] = mapped_column(String(32), nullable=False)
    doc_number_masked: Mapped[str | None] = mapped_column(String(64), nullable=True)
    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("files.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    reviewed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class Consent(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "consents"
    __table_args__ = (
        enum_check(ConsentType, column="consent_type", name="consent_type_valid"),
        enum_check(UserRole, column="role", name="role_valid"),
        Index("ix_consents_user_type", "user_id", "consent_type"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    role: Mapped[str | None] = mapped_column(String(16), nullable=True)
    consent_type: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    #: SHA-256 of the exact server-served localized notice, null only on old placeholders.
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    language: Mapped[str] = mapped_column(String(2), nullable=False)
    granted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # Null for an explicit pending/unaccepted placeholder; never imply grant.
    granted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    withdrawn_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)


class RecoveryEvidence(UUIDPrimaryKey, CreatedAt, Base):
    """Owner-enforced, private evidence for a single pending recovery request."""

    __tablename__ = "recovery_evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            ["request_id", "user_id"],
            ["phone_change_requests.id", "phone_change_requests.user_id"],
            name="request_owner",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["file_id", "user_id"],
            ["files.id", "files.owner_user_id"],
            name="file_owner",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("request_id", "file_id"),
    )

    request_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    file_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    doc_type: Mapped[str] = mapped_column(String(32), nullable=False)


class AuthSession(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "auth_sessions"
    __table_args__ = (
        Index("ix_auth_sessions_user_id", "user_id"),
        Index("ix_auth_sessions_family_id", "family_id"),
        Index("ix_auth_sessions_expires_at", "expires_at"),
        CheckConstraint("auth_method IN ('otp', 'pin')", name="auth_method_valid"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    family_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    device_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    auth_method: Mapped[str] = mapped_column(String(8), nullable=False, server_default="otp")
    issued_at: Mapped[dt.datetime] = mapped_column(nullable=False, server_default=text("now()"))
    expires_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    last_activity_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    rotated_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 0010_admin_ops (OD-8): sessions minted while the account was suspended.
    # Sticky across refresh rotation and account restore — the ordinary
    # dependency rejects restricted sessions unconditionally.
    restricted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment="Sessions minted while suspended (OD-8); sticky across refresh/restore.",
    )


class OTPEvent(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "otp_events"
    __table_args__ = (
        Index("ix_otp_events_phone_purpose_created", "phone_hash", "purpose", "created_at"),
        # J4 30-day retention purge (OTP_LOG_PURGE) filters on created_at alone.
        Index("ix_otp_events_created_at", "created_at"),
    )

    phone_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AdminUser(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "admin_users"
    __table_args__ = (
        CheckConstraint("failed_login_count >= 0", name="failed_login_count_nonnegative"),
        enum_check(AdminRole, column="role", name="role_valid"),
        enum_check(AdminStatus, column="status", name="status_valid"),
        Index("ix_admin_users_status", "status"),
    )

    email: Mapped[str] = mapped_column(CITEXT(), nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(String(24), nullable=False)
    totp_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    backup_codes_hash: Mapped[list[str] | None] = mapped_column(ARRAY(String(64)), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    failed_login_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    locked_until: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    last_login_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    last_totp_step: Mapped[int | None] = mapped_column(nullable=True)
    challenges: Mapped[dict[str, dict[str, object]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    bootstrap_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bootstrap_expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    linked_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT", use_alter=True), nullable=True, unique=True
    )
    review_identity_attested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    credential_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class AdminSession(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "admin_sessions"
    __table_args__ = (
        Index("ix_admin_sessions_admin_id", "admin_id"),
        Index("ix_admin_sessions_family_id", "family_id"),
        Index("ix_admin_sessions_expires_at", "expires_at"),
    )

    admin_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=False
    )
    family_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    device_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    issued_at: Mapped[dt.datetime] = mapped_column(nullable=False, server_default=text("now()"))
    expires_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    last_activity_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    rotated_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    recent_totp_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class ApprovalRequest(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "approval_requests"
    __table_args__ = (
        enum_check(UserRole, column="role", name="role_valid"),
        enum_check(ApprovalState, column="state", name="state_valid"),
        CheckConstraint(
            "proposed_fields IS NOT NULL OR document_refs IS NOT NULL", name="proposal_present"
        ),
        Index(
            "uq_approval_requests_active_scope",
            "user_id",
            "role",
            unique=True,
            postgresql_where=text("state IN ('draft', 'submitted')"),
        ),
        Index("ix_approval_requests_review_queue", "state", "due_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    proposed_fields: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    document_refs: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="draft")
    submitted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    due_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class ProfileChangeRequest(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "profile_change_requests"
    __table_args__ = (
        enum_check(UserRole, column="role", name="role_valid"),
        enum_check(ApprovalState, column="state", name="state_valid"),
        CheckConstraint(
            "proposed_fields IS NOT NULL OR document_refs IS NOT NULL", name="proposal_present"
        ),
        Index(
            "uq_profile_change_requests_active_scope",
            "user_id",
            "role",
            unique=True,
            postgresql_where=text("state IN ('draft', 'submitted')"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    proposed_fields: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    document_refs: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="draft")
    submitted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    due_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    baseline_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AdminActionApproval(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "admin_action_approvals"
    __table_args__ = (
        CheckConstraint(
            "checker_admin_id IS NULL OR maker_admin_id <> checker_admin_id",
            name="maker_not_checker",
        ),
        CheckConstraint("amount_paise IS NULL OR amount_paise >= 0", name="amount_nonnegative"),
        enum_check(AdminActionState, column="state", name="state_valid"),
        Index("ix_admin_action_approvals_target", "target_type", "target_id", "state"),
        Index("ix_admin_approval_assignment", "related_assignment_id", "state"),
    )

    operation_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    amount_paise: Mapped[int | None] = mapped_column(nullable=True)
    related_assignment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("booking_assignments.id", ondelete="RESTRICT"), nullable=True
    )
    maker_admin_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=False
    )
    checker_admin_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    expires_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_payload: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    executed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    executed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class PhoneChangeRequest(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "phone_change_requests"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_phone_change_requests_id_user_id"),
        enum_check(PhoneChangeState, column="state", name="state_valid"),
        Index("ix_phone_change_requests_user_state", "user_id", "state"),
        Index("ix_phone_change_requests_expiry", "expires_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    masked_target: Mapped[str] = mapped_column(String(32), nullable=False)
    target_phone_hmac: Mapped[str] = mapped_column(String(64), nullable=False)
    encrypted_target: Mapped[str | None] = mapped_column(Text, nullable=True)
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="pending_verification"
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    expires_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    not_before: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    new_phone_verified_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    notice_sent_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    completed_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    recovery_path: Mapped[str | None] = mapped_column(String(24), nullable=True)
    old_identity_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    encrypted_explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    encrypted_decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    review_evidence_ids: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)


__all__ = [
    "AdminActionApproval",
    "AdminSession",
    "AdminUser",
    "ApprovalRequest",
    "AuthSession",
    "Consent",
    "EmployerProfile",
    "File",
    "OTPEvent",
    "PhoneChangeRequest",
    "ProfileChangeRequest",
    "User",
    "UserRoleAssignment",
    "VerificationDocument",
    "WorkerProfile",
    "WorkerTrade",
]
