"""AI accounting models (migration 0013). Money is integer micro-INR; no floats.

Rows are created only by ``app.modules.ai.budget``. The database enforces price immutability,
non-overlapping price windows, the never-overspend budget bound and single in-flight attempts.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.models.common import CreatedAt, UUIDPrimaryKey


class AIPriceVersion(UUIDPrimaryKey, CreatedAt, Base):
    """One immutable verified provider price version (see ``app.modules.ai.pricing``)."""

    __tablename__ = "ai_price_versions"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "model",
            "feature",
            "effective_from",
            name="uq_ai_price_versions_start",
        ),
        CheckConstraint("currency = 'INR'", name="currency"),
        {
            "comment": (
                "Immutable verified AI price versions in integer micro-INR. Expiry is exclusive."
            )
        },
    )

    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    feature: Mapped[str] = mapped_column(Text, nullable=False)
    billing_unit: Mapped[str] = mapped_column(Text, nullable=False)
    currency: Mapped[str] = mapped_column(Text, nullable=False)
    effective_from: Mapped[dt.datetime] = mapped_column(nullable=False)
    expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    verified_on: Mapped[dt.date] = mapped_column(Date, nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    input_rate_micro_inr: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cached_input_rate_micro_inr: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    output_rate_micro_inr: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rate_micro_inr: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class AIPriceClosure(Base):
    """Append-only operator closure that ends one price version's window early (D-19-J).

    A closure is written only by the operator path with its replacement or suspension. It never
    extends a window, and the database refuses every update and delete.
    """

    __tablename__ = "ai_price_closures"
    __table_args__ = (
        CheckConstraint("length(btrim(reason)) BETWEEN 1 AND 200", name="ai_price_closures_reason"),
        {"comment": ("Append-only operator closures that end an AI price window early (D-19-J).")},
    )

    price_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "ai_price_versions.id", ondelete="RESTRICT", name="fk_ai_price_closures_version"
        ),
        primary_key=True,
    )
    effective_until: Mapped[dt.datetime] = mapped_column(nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_at: Mapped[dt.datetime] = mapped_column(nullable=False, server_default=text("now()"))


class AIBudgetCounter(Base):
    """Monthly budget per IST period and scope. ``committed + reserved <= limit`` in the DB."""

    __tablename__ = "ai_budget_counters"
    __table_args__ = (
        {"comment": "Database-authoritative monthly AI budget per IST period and scope."},
    )

    period_key: Mapped[str] = mapped_column(Text, primary_key=True)
    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    limit_micro_inr: Mapped[int] = mapped_column(BigInteger, nullable=False)
    committed_micro_inr: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    reserved_micro_inr: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    unknown_micro_inr: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    overrun_micro_inr: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    updated_at: Mapped[dt.datetime] = mapped_column(nullable=False, server_default=text("now()"))


class AIReservation(UUIDPrimaryKey, Base):
    """A conservative spend reservation, idempotent on ``reservation_key``."""

    __tablename__ = "ai_reservations"
    __table_args__ = (
        UniqueConstraint("reservation_key", name="uq_ai_reservations_key"),
        Index("ix_ai_reservations_state_created", "state", "created_at"),
        {
            "comment": (
                "Conservative AI spend reservations held until committed, released or unknown."
            )
        },
    )

    reservation_key: Mapped[str] = mapped_column(Text, nullable=False)
    period_key: Mapped[str] = mapped_column(Text, nullable=False)
    feature: Mapped[str] = mapped_column(Text, nullable=False)
    price_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_price_versions.id", ondelete="RESTRICT", name="fk_ai_reservations_price"),
        nullable=False,
    )
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    reserved_micro_inr: Mapped[int] = mapped_column(BigInteger, nullable=False)
    intent_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    actual_micro_inr: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    authoritative_micro_inr: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    release_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(nullable=False, server_default=text("now()"))
    updated_at: Mapped[dt.datetime] = mapped_column(nullable=False, server_default=text("now()"))
    decided_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class AIAttempt(UUIDPrimaryKey, Base):
    """Durable identity of one provider attempt, recorded before any submission."""

    __tablename__ = "ai_attempts"
    __table_args__ = (
        UniqueConstraint("reservation_id", "attempt_no", name="uq_ai_attempts_number"),
        Index(
            "uq_ai_attempts_single_inflight",
            "reservation_id",
            unique=True,
            postgresql_where=text("state = 'submitting'"),
        ),
        {"comment": "Durable provider attempt identity recorded before any submission."},
    )

    reservation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_reservations.id", ondelete="RESTRICT", name="fk_ai_attempts_reservation"),
        nullable=False,
    )
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(nullable=False, server_default=text("now()"))
    finished_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class AIEvaluationRecord(UUIDPrimaryKey, Base):
    """Optional, redacted evaluation content retained only with affirmative consent (<= 180 days).

    The database enforces the window, the text and deletion coupling, and the one-way deletion
    transition. ``redacted_text`` is null once deleted; the row stays as a minimal tombstone.
    """

    __tablename__ = "ai_evaluation_records"
    __table_args__ = (
        Index(
            "ix_ai_evaluation_records_expiry",
            "expires_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("ix_ai_evaluation_records_account", "account_id", "created_at"),
        {"comment": "Redacted AI evaluation content, opt-in only, deleted at 180 days at most."},
    )

    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT", name="fk_ai_evaluation_records_account"),
        nullable=False,
    )
    consent_version: Mapped[str] = mapped_column(Text, nullable=False)
    redacted_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    expires_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    deleted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)


class AITtsAudio(Base):
    """Private synthesized-audio index (migration 0014, owner decision D-19-M).

    Holds the storage key, a keyed digest (never the text), the authorised account, the source
    identity and the voice parameters. The audio bytes live only in private object storage.
    ``generated_at`` and ``expires_at`` are set once, at activation (``expires_at`` is exactly 30
    days after ``generated_at``, D-19-M). The database refuses changes to identity and to the
    retention instant, and refuses every delete.
    """

    __tablename__ = "ai_tts_audio"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'active', 'invalidated')", name="ai_tts_status"),
        CheckConstraint(
            "(generated_at IS NULL) = (expires_at IS NULL)"
            " AND (expires_at IS NULL OR expires_at = generated_at + interval '30 days')"
            " AND (status <> 'pending' OR generated_at IS NULL)"
            " AND (status <> 'active' OR generated_at IS NOT NULL)",
            name="ai_tts_retention_anchor",
        ),
        UniqueConstraint("storage_key", name="ai_tts_audio_storage_key_key"),
        Index(
            "ai_tts_one_live_digest",
            "cache_digest",
            unique=True,
            postgresql_where=text("status IN ('pending', 'active')"),
        ),
        Index("ai_tts_expiry_due", "status", "expires_at"),
        Index(
            "ai_tts_deletion_due",
            "next_attempt_at",
            postgresql_where=text("deletion_state = 'pending'"),
        ),
        Index("ai_tts_account", "account_id"),
        {"comment": "Private TTS audio index; bytes live in private object storage (D-19-M)."},
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT", name="fk_ai_tts_audio_account"),
        nullable=False,
    )
    source_kind: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    cache_digest: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    locale: Mapped[str] = mapped_column(Text, nullable=False)
    provider_language: Mapped[str] = mapped_column(Text, nullable=False)
    speaker: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    sample_rate_hz: Mapped[int] = mapped_column(Integer, nullable=False)
    template_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    characters: Mapped[int] = mapped_column(Integer, nullable=False)
    byte_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(nullable=False)
    generated_at: Mapped[dt.datetime | None] = mapped_column(
        nullable=True,
        comment=(
            "Durable instant of successful generation; the 30-day retention starts here (D-19-M)."
        ),
    )
    expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    invalidated_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    invalidation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    deletion_state: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    deleted_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    deletion_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    lease_expires_at: Mapped[dt.datetime | None] = mapped_column(nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(nullable=False)
