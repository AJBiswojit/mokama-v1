"""Authoritative text-enum definitions for database lifecycle CHECKs.

SQLAlchemy stores these values as text. Model constraints are built from these
Python enums so the application lifecycle vocabulary and PostgreSQL CHECK lists
cannot drift apart. Migrations freeze the emitted SQL at revision-generation
 time and never import this module.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable

from sqlalchemy import CheckConstraint


class TextEnum(enum.StrEnum):
    """Base for values stored as constrained text in PostgreSQL."""


def enum_check(enum_type: type[TextEnum], *, column: str, name: str) -> CheckConstraint:
    """Build a named CHECK from one authoritative enum definition."""
    values = ", ".join("'" + value.value.replace("'", "''") + "'" for value in enum_type)
    return CheckConstraint(f"{column} IN ({values})", name=name)


def enum_values(enum_type: type[TextEnum]) -> tuple[str, ...]:
    """Return stable enum values for migration/test traceability."""
    return tuple(member.value for member in enum_type)


class AccountStatus(TextEnum):
    PHONE_VERIFIED = "phone_verified"
    PROFILE_INCOMPLETE = "profile_incomplete"
    UNDER_REVIEW = "under_review"
    ACTIVE = "active"
    REJECTED = "rejected"
    SUSPENDED = "suspended"
    DELETED = "deleted"


class UserRole(TextEnum):
    WORKER = "worker"
    EMPLOYER = "employer"


class RoleStatus(TextEnum):
    INCOMPLETE = "incomplete"
    UNDER_REVIEW = "under_review"
    ACTIVE = "active"
    REJECTED = "rejected"
    SUSPENDED = "suspended"


class EmployerType(TextEnum):
    INDIVIDUAL = "individual"
    ORGANISATION = "organisation"


class FilePurpose(TextEnum):
    PROFILE_PHOTO = "profile_photo"
    ID_DOCUMENT = "id_document"
    LABOUR_CARD = "labour_card"
    DISPUTE_EVIDENCE = "dispute_evidence"
    GST_DOC = "gst_doc"
    RECOVERY_EVIDENCE = "recovery_evidence"


class ScanStatus(TextEnum):
    PENDING = "pending"
    QUARANTINED = "quarantined"
    CLEAN = "clean"
    REJECTED = "rejected"
    #: Honest no-scanner result; permitted only for isolated dev/test storage.
    SKIPPED = "skipped"


class VerificationDocumentType(TextEnum):
    LABOUR_CARD = "labour_card"
    E_SHRAM = "e_shram"
    GST = "gst"
    OTHER_ID = "other_id"


class ReviewStatus(TextEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class ConsentType(TextEnum):
    TERMS = "terms"
    PRIVACY_NOTICE = "privacy_notice"
    DATA_PROCESSING = "data_processing"
    MARKETING = "marketing"
    LOCATION = "location"
    # Prompt 19 AI purposes (migration 0013). Each is purpose-specific, affirmative and separate.
    AI_PROCESSING = "ai_processing"
    VOICE_PROCESSING = "voice_processing"
    AI_EVALUATION_RETENTION = "ai_evaluation_retention"


class AdminRole(TextEnum):
    SUPER_ADMIN = "super_admin"
    MODERATOR = "moderator"
    SUPPORT = "support"


class AdminStatus(TextEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


class ApprovalState(TextEnum):
    DRAFT = "draft"
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"
    EXPIRED = "expired"


class PhoneChangeState(TextEnum):
    PENDING_VERIFICATION = "pending_verification"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    COMPLETED = "completed"
    EXPIRED = "expired"


class AdminActionState(TextEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    EXECUTED = "executed"


class JobType(TextEnum):
    PER_DAY = "per_day"
    PER_HOUR = "per_hour"


class JobStatus(TextEnum):
    OPEN = "OPEN"
    REQUEST_PENDING = "REQUEST_PENDING"
    ACCEPTED_AWAITING_FUNDING = "ACCEPTED_AWAITING_FUNDING"
    BOOKED = "BOOKED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    DISPUTED = "DISPUTED"


class JobRequestStatus(TextEnum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    WITHDRAWN = "WITHDRAWN"


class RequestSource(TextEnum):
    EMPLOYER_SEARCH = "employer_search"
    MATCH_BLAST = "match_blast"


class InterestStatus(TextEnum):
    ACTIVE = "ACTIVE"
    WITHDRAWN = "WITHDRAWN"
    REQUESTED = "REQUESTED"


class MatchTier(TextEnum):
    BLOCK = "block"
    DISTRICT = "district"
    PINCODE = "pincode"


class AssignmentStatus(TextEnum):
    ACCEPTED_AWAITING_FUNDING = "accepted_awaiting_funding"
    BOOKED = "booked"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class PaymentMode(TextEnum):
    ESCROW = "ESCROW"
    RECORD_ONLY = "RECORD_ONLY"


class PayoutType(TextEnum):
    UPI = "upi"
    BANK = "bank"


class KYCStatus(TextEnum):
    NOT_STARTED = "not_started"
    PENDING = "pending"
    VERIFIED = "verified"
    FAILED = "failed"
    ON_HOLD = "on_hold"


class FundingPlan(TextEnum):
    FULL_UPFRONT = "full_upfront"
    PER_DAY_TRANCHE = "per_day_tranche"


class PaymentProvider(TextEnum):
    MOCK = "mock"
    CASHFREE = "cashfree"
    RAZORPAY = "razorpay"
    EXTERNAL = "external"


class WorkStatus(TextEnum):
    SCHEDULED = "SCHEDULED"
    UNFUNDED = "UNFUNDED"
    WORKER_ARRIVED = "WORKER_ARRIVED"
    ARRIVAL_CONFIRMED = "ARRIVAL_CONFIRMED"
    WORK_FINISHED = "WORK_FINISHED"
    APPROVED = "APPROVED"
    AUTO_APPROVED = "AUTO_APPROVED"
    ABSENT = "ABSENT"
    NO_SHOW = "NO_SHOW"
    CANCELLED = "CANCELLED"
    DISPUTED = "DISPUTED"
    PAID = "PAID"


class SessionStatus(TextEnum):
    SCHEDULED = "SCHEDULED"
    ON_THE_WAY = "ON_THE_WAY"
    CLOCKED_IN = "CLOCKED_IN"
    CLOCKED_OUT = "CLOCKED_OUT"
    APPROVED = "APPROVED"
    AUTO_APPROVED = "AUTO_APPROVED"
    NO_SHOW = "NO_SHOW"
    DISPUTED = "DISPUTED"
    PAID = "PAID"
    CANCELLED = "CANCELLED"


class WorkPaymentState(TextEnum):
    NOT_DUE = "NOT_DUE"
    DUE = "DUE"
    PENDING = "PENDING"
    PARTIALLY_PAID = "PARTIALLY_PAID"
    SETTLED = "SETTLED"
    CONTESTED = "CONTESTED"
    OUTSTANDING = "OUTSTANDING"
    WAIVED_BY_VALID_DECISION = "WAIVED_BY_VALID_DECISION"


class WageProposalKind(TextEnum):
    REDUCE = "reduce"
    BONUS = "bonus"


class WageProposalStatus(TextEnum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class WorkFinishRequestStatus(TextEnum):
    """Mutual early-finish request lifecycle for one daily unit (Prompt 15).

    ``SUPERSEDED`` retires a still-pending request when the worker completes
    the day normally at/after the scheduled end; silence never decides.
    """

    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"


class ArrivalConfirmationBy(TextEnum):
    EMPLOYER = "employer"
    SYSTEM = "system"


class WorkActor(TextEnum):
    WORKER = "worker"
    EMPLOYER = "employer"
    ADMIN = "admin"
    SYSTEM = "system"


class TrancheKind(TextEnum):
    DAY = "day"
    HOURLY = "hourly"
    TOPUP = "topup"
    COMPENSATION = "compensation"


class TrancheStatus(TextEnum):
    PENDING_FUNDING = "PENDING_FUNDING"
    FUNDED = "FUNDED"
    RELEASING = "RELEASING"
    RELEASED = "RELEASED"
    REFUNDING = "REFUNDING"
    REFUNDED = "REFUNDED"
    PARTIALLY_RELEASED = "PARTIALLY_RELEASED"
    ON_HOLD_DISPUTE = "ON_HOLD_DISPUTE"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"


class FundingOrderStatus(TextEnum):
    REQUESTED = "REQUESTED"
    READY = "READY"
    OPEN = "OPEN"
    PARTIALLY_CAPTURED = "PARTIALLY_CAPTURED"
    CAPTURED = "CAPTURED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


class CaptureDisposition(TextEnum):
    PENDING_REVIEW = "PENDING_REVIEW"
    APPLIED = "APPLIED"
    LATE_REFUND_REQUIRED = "LATE_REFUND_REQUIRED"
    DUPLICATE = "DUPLICATE"
    AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
    UNMATCHED = "UNMATCHED"


class PaymentOperationKind(TextEnum):
    RELEASE = "RELEASE"
    REFUND = "REFUND"
    REVERSAL = "REVERSAL"


class PaymentOperationStatus(TextEnum):
    REQUESTED = "REQUESTED"
    SUBMITTED = "SUBMITTED"
    UNKNOWN = "UNKNOWN"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"


class LedgerAccount(TextEnum):
    EMPLOYER_PAID_IN = "EMPLOYER_PAID_IN"
    ESCROW_HELD = "ESCROW_HELD"
    WORKER_PAYABLE = "WORKER_PAYABLE"
    WORKER_PAID_OUT = "WORKER_PAID_OUT"
    EMPLOYER_REFUNDED = "EMPLOYER_REFUNDED"
    PLATFORM_FEE = "PLATFORM_FEE"
    GATEWAY_FEE = "GATEWAY_FEE"
    PLATFORM_FEE_CLEARING = "PLATFORM_FEE_CLEARING"


class LedgerDirection(TextEnum):
    DEBIT = "debit"
    CREDIT = "credit"


class LedgerGroupStatus(TextEnum):
    DRAFT = "draft"
    POSTED = "posted"


class ProviderCallOperation(TextEnum):
    CREATE_ORDER = "create_order"
    CREATE_TRANSFER = "create_transfer"
    HOLD = "hold"
    RELEASE = "release"
    REFUND = "refund"
    ONBOARD_VENDOR = "onboard_vendor"


class ProviderCallStatus(TextEnum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    UNKNOWN = "unknown"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class PaymentEventStatus(TextEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    PROCESSED = "processed"
    FAILED = "failed"
    IGNORED = "ignored"
    UNRESOLVED = "unresolved"


class ReconciliationStatus(TextEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ReconciliationItemType(TextEnum):
    MISSING_AT_PROVIDER = "missing_at_provider"
    MISSING_IN_LEDGER = "missing_in_ledger"
    AMOUNT_MISMATCH = "amount_mismatch"
    STATUS_MISMATCH = "status_mismatch"


class ExternalPaymentMethod(TextEnum):
    CASH = "CASH"
    EXTERNAL_UPI = "EXTERNAL_UPI"
    OTHER = "OTHER"


class ExternalDeclarationStatus(TextEnum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    CONTESTED = "CONTESTED"
    EXPIRED = "EXPIRED"


class DisputeScopeType(TextEnum):
    JOB = "job"
    ASSIGNMENT = "assignment"
    WORK_DAY = "work_day"
    HOURLY_SESSION = "hourly_session"


class DisputeKind(TextEnum):
    FINANCIAL = "FINANCIAL"
    COMPLAINT = "COMPLAINT"


class DisputeStatus(TextEnum):
    OPEN = "OPEN"
    AWAITING_RESPONSE = "AWAITING_RESPONSE"
    UNDER_REVIEW = "UNDER_REVIEW"
    RESOLVED = "RESOLVED"
    ESCALATED = "ESCALATED"
    CLOSED = "CLOSED"


class DisputeCategory(TextEnum):
    NON_PAYMENT = "non_payment"
    WRONG_AMOUNT = "wrong_amount"
    NO_SHOW_CLAIM = "no_show_claim"
    WORK_QUALITY = "work_quality"
    CONDUCT = "conduct"
    OTHER = "other"


class DisputeDecision(TextEnum):
    FAVOUR_WORKER = "FAVOUR_WORKER"
    FAVOUR_EMPLOYER = "FAVOUR_EMPLOYER"
    SPLIT = "SPLIT"
    NEUTRAL = "NEUTRAL"


class DisputeSettlementStatus(TextEnum):
    NOT_APPLICABLE = "NOT_APPLICABLE"
    PENDING = "PENDING"
    PARTIALLY_SETTLED = "PARTIALLY_SETTLED"
    SETTLED = "SETTLED"
    OUTSTANDING = "OUTSTANDING"
    ADJUDICATED_OUTSTANDING = "ADJUDICATED_OUTSTANDING"


class MessageAuthorType(TextEnum):
    WORKER = "worker"
    EMPLOYER = "employer"
    ADMIN = "admin"
    SYSTEM = "system"


class HonourEventType(TextEnum):
    """Stable Honour event catalogue (binding Part M M6 with the E8 weights).

    One enum so later producer modules cannot misspell an event type. The
    positive and negative policies behind each value are documented in
    ``docs/HONOUR.md``; weights resolve from the typed ``HONOUR_*`` settings.
    """

    COMPLETED_WORK = "completed_work"
    FAST_ACCEPT = "fast_accept"
    NO_RESPONSE = "no_response"
    REJECTED_REQUEST = "rejected_request"
    WORKER_NO_SHOW = "worker_no_show"
    WORKER_CANCEL = "worker_cancel"
    EMPLOYER_ON_TIME = "employer_on_time"
    FUNDING_MISSED = "funding_missed"
    EMPLOYER_LATE_CANCEL = "employer_late_cancel"
    EMPLOYER_SILENT_REVIEW = "employer_silent_review"
    DISPUTE_RAISED = "dispute_raised"
    DISPUTE_LOST = "dispute_lost"
    DISPUTE_WON = "dispute_won"
    DISPUTE_NEUTRAL = "dispute_neutral"
    DISPUTE_FRIVOLOUS = "dispute_frivolous"
    ADMIN_ADJUST = "admin_adjust"
    CORRECTION = "correction"


class HonourAppealStatus(TextEnum):
    OPEN = "open"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    CLOSED = "closed"


class NotificationChannel(TextEnum):
    IN_APP = "in_app"
    SMS = "sms"
    WHATSAPP = "whatsapp"
    PUSH = "push"
    EMAIL = "email"


class DeliveryStatus(TextEnum):
    QUEUED = "queued"
    SENT = "sent"
    DELIVERED = "delivered"
    FAILED = "failed"


class ScheduledActionStatus(TextEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    CANCELLED = "cancelled"
    FAILED = "failed"


class ScheduledActionErrorClass(TextEnum):
    """Terminal failure classification (Prompt 09, Part E11 step 4).

    Retryable infrastructure failures are not terminal classes: they stay in
    ``pending`` with a backoff and only become ``exhausted`` when the attempt
    budget is spent. An obsolete action is never an error: it completes as an
    explicit safe no-op.
    """

    INVALID_PAYLOAD = "invalid_payload"
    UNSUPPORTED_HANDLER = "unsupported_handler"
    DEFINITIVE_REJECTION = "definitive_rejection"
    UNCERTAIN_EXTERNAL = "uncertain_external"
    EXHAUSTED = "exhausted"


class AuditActorType(TextEnum):
    ADMIN = "admin"
    SYSTEM = "system"
    USER = "user"


class RiskFlagType(TextEnum):
    DUPLICATE_PHONE_DEVICE = "duplicate_phone_device"
    DUPLICATE_DOCUMENT = "duplicate_document"
    DUPLICATE_IDENTITY_PROFILE = "duplicate_identity_profile"
    SUSPICIOUS_OTP_PATTERN = "suspicious_otp_pattern"
    RAPID_CANCELLATIONS = "rapid_cancellations"


class RiskFlagStatus(TextEnum):
    OPEN = "open"
    REVIEWED = "reviewed"
    DISMISSED = "dismissed"
    # E-5 Option B (0010_admin_ops): explicit escalation state, persisted
    # and constrained — never a JSON marker on a reviewed row.
    ESCALATED = "escalated"


class DataRequestType(TextEnum):
    EXPORT = "export"
    DELETE = "delete"
    CORRECT = "correct"


class DataRequestStatus(TextEnum):
    REQUESTED = "requested"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    REJECTED = "rejected"


class UserReportStatus(TextEnum):
    OPEN = "open"
    REVIEWED = "reviewed"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class AIFeature(TextEnum):
    JOB_PARSE = "job_parse"
    DISPUTE_SUMMARY = "dispute_summary"
    DUPLICATE_FLAG = "duplicate_flag"
    STT = "stt"
    TTS = "tts"


# Keep this import-time check explicit: an empty enum would create an invalid
# SQL CHECK and signal a schema authoring error before migration generation.
def _assert_nonempty(enum_types: Iterable[type[TextEnum]]) -> None:
    if any(not tuple(enum_type) for enum_type in enum_types):
        raise ValueError("database lifecycle enums must not be empty")


_assert_nonempty(
    [
        AccountStatus,
        UserRole,
        RoleStatus,
        EmployerType,
        FilePurpose,
        ScanStatus,
        VerificationDocumentType,
        ReviewStatus,
        ConsentType,
        AdminRole,
        AdminStatus,
        ApprovalState,
        PhoneChangeState,
        AdminActionState,
        JobType,
        JobStatus,
        JobRequestStatus,
        RequestSource,
        InterestStatus,
        MatchTier,
        AssignmentStatus,
        PaymentMode,
        PayoutType,
        KYCStatus,
        FundingPlan,
        PaymentProvider,
        WorkStatus,
        SessionStatus,
        WorkPaymentState,
        WageProposalKind,
        WageProposalStatus,
        TrancheKind,
        TrancheStatus,
        FundingOrderStatus,
        CaptureDisposition,
        PaymentOperationKind,
        PaymentOperationStatus,
        LedgerAccount,
        LedgerDirection,
        LedgerGroupStatus,
        ProviderCallOperation,
        ProviderCallStatus,
        PaymentEventStatus,
        ReconciliationStatus,
        ReconciliationItemType,
        ExternalPaymentMethod,
        ExternalDeclarationStatus,
        DisputeScopeType,
        DisputeKind,
        DisputeStatus,
        DisputeCategory,
        DisputeDecision,
        DisputeSettlementStatus,
        MessageAuthorType,
        HonourEventType,
        HonourAppealStatus,
        NotificationChannel,
        DeliveryStatus,
        ScheduledActionStatus,
        ScheduledActionErrorClass,
        AuditActorType,
        RiskFlagType,
        RiskFlagStatus,
        DataRequestType,
        DataRequestStatus,
        UserReportStatus,
        AIFeature,
    ]
)
