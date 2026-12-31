"""Private text-to-speech audio cache index (Prompt 19, Batch 19C-2, owner decision D-19-M).

The bytes live in private object storage under a random key. This module owns the index row that
says who may receive which object, until when, and in what lifecycle state. The rules:

* Retention is at most 30 days from successful generation (D-19-M), fixed once at activation.
  A cache hit never extends it; admission does not start the clock.
* Access is refused immediately at or after ``expires_at`` (checked on every read, independently
  of the sweep).
* Invalidation (withdrawal, source loss, expiry, failed generation) sets ``status`` and the reason.
  Physical deletion is a separate, lease-protected step tracked in ``deletion_state``, and only
  confirmed deletion marks the row ``deleted``. Missing objects are an idempotent success.
* The digest is keyed with the application secret over the recipient, source identity and voice
  parameters, plus a SHA-256 of the text. It is never the bare text hash, so a guess cannot be
  confirmed from storage or the index.
* Nothing here touches financial accounting, reservations, attempts or reconciliation rows.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import and_, or_, select, update

from app.core.logging import get_logger
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.ai import AITtsAudio
from app.db.models.trust_ops import Notification

logger = get_logger(__name__)

#: Owner decision D-19-M: at most 30 calendar days from successful generation.
RETENTION: Final = dt.timedelta(days=30)
#: A pending row older than this never completed; it is invalidated as generation_failed.
PENDING_TTL: Final = dt.timedelta(minutes=10)
#: Physical deletion lease: long enough for one object delete, short enough to recover a crash.
DELETE_LEASE: Final = dt.timedelta(minutes=5)
#: Deletion retries back off to a bounded ceiling, so persistent failures stay visible.
_BACKOFF_SECONDS: Final = (60, 300, 900, 3600)
MAX_DELETE_ATTEMPTS_BEFORE_ALERT: Final = 24
#: Bounded batches keep each sweep transaction small and resumable.
SWEEP_BATCH: Final = 100

INVALIDATION_REASONS: Final = frozenset(
    {
        "expired",
        "consent_withdrawn",
        "source_unavailable",
        "authorization_revoked",
        "account_erasure",
        "policy_changed",
        "generation_failed",
        "orphaned",
    }
)

Clock = Callable[[], dt.datetime]


@dataclass(frozen=True, slots=True)
class CacheSource:
    """The identity of a cached item. The text itself is hashed, never stored here."""

    kind: str
    source_id: uuid.UUID
    text_sha256: str
    locale: str
    provider_language: str
    template_version: int


def cache_digest(
    secret: bytes,
    *,
    account: uuid.UUID,
    source: CacheSource,
    speaker: str,
    model: str,
    sample_rate_hz: int,
) -> str:
    """Keyed digest identifying one live cache entry for one recipient and one voice request."""
    canonical = json.dumps(
        {
            "account": str(account),
            "kind": source.kind,
            "source": str(source.source_id),
            "text_sha256": source.text_sha256,
            "locale": source.locale,
            "provider_language": source.provider_language,
            "template_version": source.template_version,
            "speaker": speaker,
            "model": model,
            "sample_rate_hz": sample_rate_hz,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(secret, b"tts-cache:v1\x00" + canonical, hashlib.sha256).hexdigest()


async def find_active(
    session: TransactionSession,
    *,
    account: uuid.UUID,
    digest: str,
    source_id: uuid.UUID,
    now: dt.datetime,
) -> AITtsAudio | None:
    """The live, unexpired row for this recipient and digest, or ``None``."""
    return (
        await session.raw.execute(
            select(AITtsAudio).where(
                AITtsAudio.account_id == account,
                AITtsAudio.cache_digest == digest,
                AITtsAudio.source_id == source_id,
                AITtsAudio.status == "active",
                AITtsAudio.expires_at > now,
            )
        )
    ).scalar_one_or_none()


async def expire_stale_for(
    session: TransactionSession,
    *,
    account: uuid.UUID,
    digest: str,
    source_id: uuid.UUID,
    now: dt.datetime,
) -> int:
    """Invalidate an expired live row for this recipient and digest so a fresh one can be written.

    Expiry is enforced on the serve path, not only by the sweep: an expired row is never served,
    and it is invalidated here so that it no longer occupies the one-live-row-per-digest slot.
    """
    return await invalidate_rows(
        session,
        where=and_(
            AITtsAudio.account_id == account,
            AITtsAudio.cache_digest == digest,
            AITtsAudio.source_id == source_id,
            AITtsAudio.status == "active",
            AITtsAudio.expires_at <= now,
        ),
        reason="expired",
        now=now,
    )


async def insert_pending(
    session: TransactionSession,
    *,
    row_id: uuid.UUID,
    account: uuid.UUID,
    source: CacheSource,
    digest: str,
    storage_key: str,
    speaker: str,
    model: str,
    sample_rate_hz: int,
    characters: int,
    now: dt.datetime,
) -> None:
    """Reserve the index entry before any provider call. Raises on a second live entry."""
    session.raw.add(
        AITtsAudio(
            id=row_id,
            account_id=account,
            source_kind=source.kind,
            source_id=source.source_id,
            cache_digest=digest,
            storage_key=storage_key,
            status="pending",
            locale=source.locale,
            provider_language=source.provider_language,
            speaker=speaker,
            model=model,
            sample_rate_hz=sample_rate_hz,
            template_version=source.template_version,
            characters=characters,
            byte_size=None,
            created_at=now,
            expires_at=None,
            generated_at=None,
            deletion_state="pending",
            deletion_attempts=0,
            updated_at=now,
        )
    )
    await session.raw.flush()


async def activate(
    session: TransactionSession, *, row_id: uuid.UUID, byte_size: int, now: dt.datetime
) -> bool:
    """Make a generated object servable. Only a pending row can become active."""
    result = await session.raw.execute(
        update(AITtsAudio)
        .where(AITtsAudio.id == row_id, AITtsAudio.status == "pending")
        .values(
            status="active",
            byte_size=byte_size,
            generated_at=now,
            expires_at=now + RETENTION,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def invalidate_rows(
    session: TransactionSession,
    *,
    where: Any,
    reason: str,
    now: dt.datetime,
) -> int:
    """Invalidate matching live rows. Expiry is never changed; deletion is scheduled."""
    if reason not in INVALIDATION_REASONS:
        raise ValueError("unknown invalidation reason")
    result = await session.raw.execute(
        update(AITtsAudio)
        .where(where, AITtsAudio.status.in_(("pending", "active")))
        .values(
            status="invalidated",
            invalidated_at=now,
            invalidation_reason=reason,
            next_attempt_at=now,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def invalidate_account(
    session: TransactionSession, *, account: uuid.UUID, reason: str, now: dt.datetime
) -> int:
    """Used on consent withdrawal: every live entry for the account is invalidated at once."""
    return await invalidate_rows(
        session, where=AITtsAudio.account_id == account, reason=reason, now=now
    )


async def invalidate_one(
    session: TransactionSession, *, row_id: uuid.UUID, reason: str, now: dt.datetime
) -> int:
    return await invalidate_rows(session, where=AITtsAudio.id == row_id, reason=reason, now=now)


def _backoff(attempts: int) -> dt.timedelta:
    index = min(max(attempts - 1, 0), len(_BACKOFF_SECONDS) - 1)
    return dt.timedelta(seconds=_BACKOFF_SECONDS[index])


async def sweep_once(
    sessionmaker: Any,
    storage: Any,
    *,
    now: dt.datetime,
    lease_token: uuid.UUID | None = None,
    batch: int = SWEEP_BATCH,
) -> dict[str, int]:
    """One bounded, resumable pass. Safe to run repeatedly and concurrently.

    Phase 1 (one transaction): invalidate what must no longer be served. Expired live rows,
    pending rows that never completed, and live rows whose source notification is gone. Access is
    refused on read regardless of this phase, so a delayed sweep never extends access.

    Phase 2 (per row, lease-protected): delete the object, then mark the row deleted. A row is
    claimed under a lease, so two sweeps never delete the same row together. A lost lease means
    the row is left for the current holder.
    """
    token = lease_token or uuid.uuid4()
    counts = {"invalidated": 0, "deleted": 0, "failed": 0, "alerts": 0, "lease_lost": 0}

    async with UnitOfWork(sessionmaker) as uow:
        live_source_exists = (
            select(Notification.id).where(Notification.id == AITtsAudio.source_id).exists()
        )
        candidates = (
            await uow.session.raw.execute(
                select(AITtsAudio.id, AITtsAudio.status, AITtsAudio.expires_at)
                .where(
                    or_(
                        and_(AITtsAudio.status == "active", AITtsAudio.expires_at <= now),
                        and_(
                            AITtsAudio.status == "pending",
                            AITtsAudio.created_at <= now - PENDING_TTL,
                        ),
                        and_(
                            AITtsAudio.status == "active",
                            ~live_source_exists,
                        ),
                    )
                )
                .order_by(AITtsAudio.created_at)
                .limit(batch)
            )
        ).all()
        for row_id, status, expires_at in candidates:
            if status == "active" and expires_at <= now:
                reason = "expired"
            elif status == "pending":
                reason = "generation_failed"
            else:
                reason = "source_unavailable"
            counts["invalidated"] += await invalidate_one(
                uow.session, row_id=row_id, reason=reason, now=now
            )

    async with UnitOfWork(sessionmaker) as uow:
        due = (
            await uow.session.raw.execute(
                select(AITtsAudio.id, AITtsAudio.storage_key, AITtsAudio.deletion_attempts)
                .where(
                    AITtsAudio.status == "invalidated",
                    AITtsAudio.deletion_state == "pending",
                    or_(
                        AITtsAudio.next_attempt_at.is_(None),
                        AITtsAudio.next_attempt_at <= now,
                    ),
                    or_(
                        AITtsAudio.lease_expires_at.is_(None),
                        AITtsAudio.lease_expires_at <= now,
                    ),
                )
                .order_by(AITtsAudio.next_attempt_at.nulls_first())
                .limit(batch)
                .with_for_update(skip_locked=True)
            )
        ).all()
        claimed: list[tuple[uuid.UUID, str, int]] = []
        for row_id, key, attempts in due:
            result = await uow.session.raw.execute(
                update(AITtsAudio)
                .where(AITtsAudio.id == row_id)
                .values(lease_token=token, lease_expires_at=now + DELETE_LEASE, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if int(getattr(result, "rowcount", 0) or 0) == 1:
                claimed.append((row_id, key, attempts))

    for row_id, key, attempts in claimed:
        try:
            await storage.delete_final(key)
        except Exception as exc:
            counts["failed"] += 1
            attempts_after = attempts + 1
            if attempts_after >= MAX_DELETE_ATTEMPTS_BEFORE_ALERT:
                counts["alerts"] += 1
                logger.error(
                    "ai_tts_deletion_persistent_failure",
                    attempts=attempts_after,
                    error_type=type(exc).__name__,
                )
            async with UnitOfWork(sessionmaker) as uow:
                await uow.session.raw.execute(
                    update(AITtsAudio)
                    .where(AITtsAudio.id == row_id, AITtsAudio.lease_token == token)
                    .values(
                        deletion_attempts=attempts_after,
                        next_attempt_at=now + _backoff(attempts_after),
                        last_error="storage_delete_failed",
                        lease_token=None,
                        lease_expires_at=None,
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
            continue

        async with UnitOfWork(sessionmaker) as uow:
            result = await uow.session.raw.execute(
                update(AITtsAudio)
                .where(AITtsAudio.id == row_id, AITtsAudio.lease_token == token)
                .values(
                    deletion_state="deleted",
                    deleted_at=now,
                    deletion_attempts=attempts + 1,
                    last_error=None,
                    lease_token=None,
                    lease_expires_at=None,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if int(getattr(result, "rowcount", 0) or 0) == 1:
                counts["deleted"] += 1
            else:
                counts["lease_lost"] += 1
    return counts


__all__ = [
    "DELETE_LEASE",
    "INVALIDATION_REASONS",
    "PENDING_TTL",
    "RETENTION",
    "CacheSource",
    "activate",
    "cache_digest",
    "find_active",
    "insert_pending",
    "invalidate_account",
    "invalidate_one",
    "invalidate_rows",
    "sweep_once",
]
