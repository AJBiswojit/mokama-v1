"""Optional AI evaluation retention (Prompt 19 Batch 19A).

Evaluation content is retained only with separate, affirmative ``ai_evaluation_retention`` consent.
It is:

* redacted before storage (``sanitize_for_model``), so an unredacted value is refused rather than
stored;
* bound to the notice version that authorised it;
* retained for at most 180 days, enforced by a database CHECK, not only here;
* unavailable once expired, even before the sweep runs;
* deleted by a set-based, idempotent sweep that clears the text and records ``deleted_at``.

Processing consent never authorises retention. Withdrawing evaluation consent prevents new retention
through the same transaction boundary as processing (account row ``FOR SHARE``). It does not delete
records already retained, which expire on their own schedule. Deletion never touches budget,
reservation or audit rows.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Final

from sqlalchemy import select, text

from app.core.clock import Clock
from app.core.uow import UnitOfWork
from app.db.models.ai import AIEvaluationRecord
from app.modules.ai import consent
from app.modules.ai.privacy import sanitize_for_model

MAX_RETENTION: Final = dt.timedelta(days=180)


async def store_evaluation(
    sessions: Any,
    clock: Clock,
    *,
    account: uuid.UUID,
    content: str,
    production: bool,
) -> dict[str, Any]:
    """Store one redacted evaluation record, authorised in the same transaction that writes it."""
    now = clock.now()
    async with UnitOfWork(sessions) as uow:
        version = await consent.require_granted(
            uow.session,
            account,
            consent.PURPOSE_EVALUATION_RETENTION,
            production=production,
        )
        redacted = sanitize_for_model(content)
        record = AIEvaluationRecord(
            account_id=account,
            consent_version=version,
            redacted_text=redacted,
            created_at=now,
            expires_at=now + MAX_RETENTION,
            deleted_at=None,
        )
        uow.session.raw.add(record)
        await uow.session.flush()
        result: dict[str, Any] = {"id": record.id, "expires_at": record.expires_at}
    return result


async def purge_expired(sessions: Any, clock: Clock, *, limit: int = 500) -> int:
    """Delete (clear and mark) expired evaluation text. Idempotent: deleted rows are never re-
    selected.

    Set-based, batched and ``SKIP LOCKED``, so concurrent sweeps cannot double-process a row.
    Returns the
    number of records deleted by this call.
    """
    now = clock.now()
    async with UnitOfWork(sessions) as uow:
        result = await uow.session.raw.execute(
            text(
                """
                UPDATE public.ai_evaluation_records
                   SET redacted_text = NULL, deleted_at = :now
                 WHERE id IN (
                     SELECT id FROM public.ai_evaluation_records
                      WHERE deleted_at IS NULL AND expires_at <= :now
                      ORDER BY expires_at
                      LIMIT :limit
                      FOR UPDATE SKIP LOCKED)
                """
            ),
            {"now": now, "limit": limit},
        )
        deleted = int(getattr(result, "rowcount", 0) or 0)
    return deleted


async def readable(sessions: Any, clock: Clock, *, account: uuid.UUID) -> list[dict[str, Any]]:
    """The caller's own unexpired, undeleted evaluation records. Never another account's."""
    now = clock.now()
    async with UnitOfWork(sessions) as uow:
        rows = (
            (
                await uow.session.raw.execute(
                    select(AIEvaluationRecord)
                    .where(
                        AIEvaluationRecord.account_id == account,
                        AIEvaluationRecord.deleted_at.is_(None),
                        AIEvaluationRecord.expires_at > now,
                    )
                    .order_by(AIEvaluationRecord.created_at, AIEvaluationRecord.id)
                )
            )
            .scalars()
            .all()
        )
        out = [
            {"id": row.id, "content": row.redacted_text, "expires_at": row.expires_at}
            for row in rows
        ]
    return out


__all__ = ["MAX_RETENTION", "purge_expired", "readable", "store_evaluation"]
