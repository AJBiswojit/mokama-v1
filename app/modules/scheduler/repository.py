"""SQL for the Prompt 09 scheduler (layering: repositories hold SQL only).

All statements run under the existing :class:`~app.core.uow.UnitOfWork` and
its :class:`~app.core.uow.TransactionSession` view. The claim query follows
Part E11 exactly: due pending rows, ``FOR UPDATE SKIP LOCKED``, bounded batch.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError

from app.core.uow import TransactionSession
from app.db.models.trust_ops import ScheduledAction


async def insert_action(
    session: TransactionSession,
    *,
    logical_key: str,
    action_type: str,
    entity_type: str,
    entity_id: uuid.UUID,
    generation: int,
    run_at: dt.datetime,
    payload: dict[str, Any] | None,
) -> ScheduledAction | None:
    """Insert one action; returns None when the logical key already exists.

    The unique constraint on ``logical_key`` is the durable deduplication
    authority. A concurrent materializer loses the race cleanly instead of
    creating a duplicate logical occurrence. A savepoint keeps the caller's
    transaction usable after the conflict.
    """
    row = ScheduledAction(
        logical_key=logical_key,
        action_type=action_type,
        entity_type=entity_type,
        entity_id=entity_id,
        generation=generation,
        run_at=run_at,
        original_run_at=run_at,
        status="pending",
        payload=payload,
    )
    try:
        async with session.raw.begin_nested():
            session.raw.add(row)
            await session.flush()
    except IntegrityError:
        return None
    return row


async def by_logical_key(
    session: TransactionSession, logical_key: str, *, lock: bool = False
) -> ScheduledAction | None:
    stmt = select(ScheduledAction).where(ScheduledAction.logical_key == logical_key)
    if lock:
        stmt = stmt.with_for_update()
    return cast(ScheduledAction | None, await session.raw.scalar(stmt))


async def active_by_entity(
    session: TransactionSession, action_type: str, entity_id: uuid.UUID
) -> ScheduledAction | None:
    return cast(
        ScheduledAction | None,
        await session.raw.scalar(
            select(ScheduledAction)
            .where(
                ScheduledAction.action_type == action_type,
                ScheduledAction.entity_id == entity_id,
                ScheduledAction.status.in_(("pending", "running")),
            )
            .with_for_update()
        ),
    )


async def latest_generation(
    session: TransactionSession, action_type: str, entity_id: uuid.UUID
) -> int:
    """The highest generation ever created for one durable business identity.

    Read-only, and deliberately *not* filtered by status: a completed, failed or
    cancelled generation still owns its number, so a reopen always schedules a
    strictly newer generation. Reusing a number can never work (the logical key is
    unique) and picking a fixed ``2`` silently stops the obligation existing after
    the second reopen. Returns ``0`` when this entity has no action of that type.
    """
    value = await session.raw.scalar(
        select(func.max(ScheduledAction.generation)).where(
            ScheduledAction.action_type == action_type,
            ScheduledAction.entity_id == entity_id,
        )
    )
    return int(value or 0)


async def latest_row(
    session: TransactionSession, action_type: str, entity_id: uuid.UUID
) -> ScheduledAction | None:
    """The newest generation of one durable business action, in any state.

    Read-only. Used by a handler that must decide a *business* question ("is this
    listing's deadline already overdue?") from the obligation that was actually
    created, rather than assuming one generation is always live.
    """
    return cast(
        ScheduledAction | None,
        await session.raw.scalar(
            select(ScheduledAction)
            .where(
                ScheduledAction.action_type == action_type,
                ScheduledAction.entity_id == entity_id,
            )
            .order_by(ScheduledAction.generation.desc())
            .limit(1)
        ),
    )


async def pending_exists(
    session: TransactionSession, action_type: str, entity_id: uuid.UUID
) -> bool:
    """Whether one durable business identity currently owns a live obligation."""
    found = await session.raw.scalar(
        select(ScheduledAction.id)
        .where(
            ScheduledAction.action_type == action_type,
            ScheduledAction.entity_id == entity_id,
            ScheduledAction.status == "pending",
        )
        .limit(1)
    )
    return bool(found)


async def lock_action(session: TransactionSession, action_id: uuid.UUID) -> ScheduledAction | None:
    """Lock one action row for fence validation or state recording."""
    return cast(
        ScheduledAction | None,
        await session.raw.scalar(
            select(ScheduledAction).where(ScheduledAction.id == action_id).with_for_update()
        ),
    )


async def claim_due(
    session: TransactionSession,
    *,
    now: dt.datetime,
    limit: int,
    max_attempts: int,
    lease_seconds: int,
) -> list[ScheduledAction]:
    """Claim one bounded batch of due rows (Part E11 steps 1-2).

    Attempts are reserved at claim time: a crash after this commit consumes the
    claim, so crash recovery can never bypass the attempt budget.
    """
    rows = list(
        (
            await session.raw.scalars(
                select(ScheduledAction)
                .where(
                    ScheduledAction.status == "pending",
                    ScheduledAction.attempts < max_attempts,
                    ScheduledAction.run_at <= now,
                )
                .order_by(ScheduledAction.run_at, ScheduledAction.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )
    for row in rows:
        row.status = "running"
        row.attempts += 1
        row.lease_token = uuid.uuid4()
        row.lease_expires_at = now + dt.timedelta(seconds=lease_seconds)
        row.fencing_token += 1
        row.claimed_at = now
        row.last_attempt_at = now
    return rows


async def expired_running(
    session: TransactionSession, *, now: dt.datetime, limit: int
) -> list[ScheduledAction]:
    return list(
        (
            await session.raw.scalars(
                select(ScheduledAction)
                .where(
                    ScheduledAction.status == "running",
                    ScheduledAction.lease_expires_at.is_not(None),
                    ScheduledAction.lease_expires_at <= now,
                )
                .order_by(ScheduledAction.lease_expires_at, ScheduledAction.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )


async def renew_lease(
    session: TransactionSession,
    *,
    action_id: uuid.UUID,
    lease_token: uuid.UUID,
    fencing_token: int,
    now: dt.datetime,
    lease_seconds: int,
) -> bool:
    """Bounded fenced renewal: only the current unexpired owner may extend."""
    result = await session.raw.execute(
        update(ScheduledAction)
        .where(
            ScheduledAction.id == action_id,
            ScheduledAction.status == "running",
            ScheduledAction.lease_token == lease_token,
            ScheduledAction.fencing_token == fencing_token,
            ScheduledAction.lease_expires_at > now,
            ScheduledAction.cancelled_at.is_(None),
            ScheduledAction.superseded_by.is_(None),
        )
        .values(lease_expires_at=now + dt.timedelta(seconds=lease_seconds))
    )
    return bool(cast("CursorResult[Any]", result).rowcount == 1)


async def oldest_due_lag(session: TransactionSession, *, now: dt.datetime) -> float | None:
    """Seconds between ``now`` and the oldest due-but-unclaimed pending row."""
    oldest = await session.raw.scalar(
        select(func.min(ScheduledAction.run_at)).where(
            ScheduledAction.status == "pending", ScheduledAction.run_at <= now
        )
    )
    if oldest is None:
        return None
    return max(0.0, (now - oldest).total_seconds())


async def existing_occurrence(
    session: TransactionSession, logical_key: str
) -> ScheduledAction | None:
    """Any lifecycle state counts: a completed occurrence is never recreated."""
    return await by_logical_key(session, logical_key)
