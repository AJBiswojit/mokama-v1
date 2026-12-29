"""SQL repositories for notification inbox, preferences and event materialization."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from app.core.pagination import Cursor, cursor_offset_predicate
from app.core.uow import TransactionSession
from app.db.models.identity import PhoneChangeRequest, User
from app.db.models.trust_ops import (
    Notification,
    NotificationDelivery,
    NotificationPreference,
    OutboxEvent,
)


async def account(
    session: TransactionSession, user_id: uuid.UUID, *, lock: bool = False
) -> User | None:
    statement = select(User).where(User.id == user_id)
    if lock:
        statement = statement.with_for_update()
    return cast(User | None, await session.raw.scalar(statement))


async def recovery_request(
    session: TransactionSession, request_id: uuid.UUID, *, lock: bool = False
) -> PhoneChangeRequest | None:
    statement = select(PhoneChangeRequest).where(PhoneChangeRequest.id == request_id)
    if lock:
        statement = statement.with_for_update()
    return cast(PhoneChangeRequest | None, await session.raw.scalar(statement))


async def preferences(
    session: TransactionSession, user_id: uuid.UUID
) -> list[NotificationPreference]:
    return list(
        (
            await session.raw.scalars(
                select(NotificationPreference)
                .where(NotificationPreference.user_id == user_id)
                .order_by(NotificationPreference.event_class, NotificationPreference.channel)
            )
        ).all()
    )


async def preference_map(
    session: TransactionSession, user_id: uuid.UUID
) -> dict[tuple[str, str], bool]:
    return {
        (row.channel, row.event_class): row.enabled for row in await preferences(session, user_id)
    }


async def upsert_preferences(
    session: TransactionSession,
    user_id: uuid.UUID,
    changes: Sequence[dict[str, Any]],
) -> None:
    for change in changes:
        statement = insert(NotificationPreference).values(
            user_id=user_id,
            channel=change["channel"],
            event_class=change["event_class"],
            enabled=change["enabled"],
        )
        await session.raw.execute(
            statement.on_conflict_do_update(
                constraint="uq_notification_preferences_user_id_channel_event_class",
                set_={"enabled": statement.excluded.enabled, "updated_at": func.now()},
            )
        )


async def unread_count(
    session: TransactionSession,
    user_id: uuid.UUID,
    *,
    types: frozenset[str] | None = None,
) -> int:
    statement = (
        select(func.count())
        .select_from(Notification)
        .where(Notification.user_id == user_id, Notification.read_at.is_(None))
    )
    if types is not None:
        statement = statement.where(Notification.notification_type.in_(types))
    return int(await session.raw.scalar(statement) or 0)


async def list_notifications(
    session: TransactionSession,
    user_id: uuid.UUID,
    *,
    cursor: Cursor | None,
    limit: int,
    types: frozenset[str] | None = None,
) -> list[Notification]:
    statement = select(Notification).where(Notification.user_id == user_id)
    if types is not None:
        statement = statement.where(Notification.notification_type.in_(types))
    if cursor is not None:
        statement = statement.where(
            cursor_offset_predicate(
                cursor,
                created_at_column=Notification.created_at,
                id_column=Notification.id,
            )
        )
    statement = statement.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(
        limit + 1
    )
    return list((await session.raw.scalars(statement)).all())


async def notification_by_dedupe_key(
    session: TransactionSession, dedupe_key: str
) -> Notification | None:
    return cast(
        Notification | None,
        await session.raw.scalar(
            select(Notification).where(Notification.dedupe_key == dedupe_key).with_for_update()
        ),
    )


async def add_notification(
    session: TransactionSession,
    notification: Notification,
) -> None:
    session.raw.add(notification)
    await session.raw.flush()


async def add_delivery(session: TransactionSession, delivery: NotificationDelivery) -> None:
    session.raw.add(delivery)
    await session.raw.flush()


async def owner_notification(
    session: TransactionSession, user_id: uuid.UUID, notification_id: uuid.UUID
) -> Notification | None:
    return cast(
        Notification | None,
        await session.raw.scalar(
            select(Notification)
            .where(
                Notification.id == notification_id,
                Notification.user_id == user_id,
            )
            .with_for_update()
        ),
    )


async def mark_read(
    session: TransactionSession,
    user_id: uuid.UUID,
    notification_id: uuid.UUID,
    read_at: Any,
) -> bool:
    result = await session.raw.execute(
        update(Notification)
        .where(
            Notification.id == notification_id,
            Notification.user_id == user_id,
            Notification.read_at.is_(None),
        )
        .values(read_at=read_at)
        .returning(Notification.id)
    )
    return result.scalar_one_or_none() is not None


async def mark_all_read(
    session: TransactionSession,
    user_id: uuid.UUID,
    read_at: Any,
    *,
    types: frozenset[str] | None = None,
) -> int:
    statement = update(Notification).where(
        Notification.user_id == user_id, Notification.read_at.is_(None)
    )
    if types is not None:
        statement = statement.where(Notification.notification_type.in_(types))
    result = await session.raw.execute(statement.values(read_at=read_at).returning(Notification.id))
    return len(result.scalars().all())


async def outbox_for_claim(
    session: TransactionSession,
    *,
    now: Any,
    limit: int,
    max_attempts: int,
) -> list[OutboxEvent]:
    return list(
        (
            await session.raw.scalars(
                select(OutboxEvent)
                .where(
                    OutboxEvent.status == "pending",
                    OutboxEvent.attempts < max_attempts,
                    (OutboxEvent.next_attempt_at.is_(None)) | (OutboxEvent.next_attempt_at <= now),
                    (OutboxEvent.lease_expires_at.is_(None))
                    | (OutboxEvent.lease_expires_at <= now),
                )
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )


async def expired_exhausted_outbox(
    session: TransactionSession, *, now: Any, max_attempts: int, limit: int
) -> list[OutboxEvent]:
    return list(
        (
            await session.raw.scalars(
                select(OutboxEvent)
                .where(
                    OutboxEvent.status == "pending",
                    OutboxEvent.attempts >= max_attempts,
                    OutboxEvent.lease_expires_at.is_not(None),
                    OutboxEvent.lease_expires_at <= now,
                )
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )


async def get_owned_outbox(
    session: TransactionSession,
    event_id: uuid.UUID,
    token: uuid.UUID,
    fence: int,
    *,
    now: Any,
) -> OutboxEvent | None:
    return cast(
        OutboxEvent | None,
        await session.raw.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.id == event_id,
                OutboxEvent.status == "pending",
                OutboxEvent.lease_token == token,
                OutboxEvent.fencing_token == fence,
                OutboxEvent.lease_expires_at > now,
            )
            .with_for_update()
        ),
    )


async def deliveries_for_claim(
    session: TransactionSession, *, now: Any, max_attempts: int, limit: int
) -> list[NotificationDelivery]:
    return list(
        (
            await session.raw.scalars(
                select(NotificationDelivery)
                .where(
                    NotificationDelivery.status == "queued",
                    NotificationDelivery.attempts < max_attempts,
                    or_(
                        NotificationDelivery.outcome.is_(None),
                        NotificationDelivery.outcome.in_(("retryable_failure", "deferred")),
                    ),
                    or_(
                        NotificationDelivery.next_attempt_at.is_(None),
                        NotificationDelivery.next_attempt_at <= now,
                    ),
                    or_(
                        NotificationDelivery.lease_expires_at.is_(None),
                        NotificationDelivery.lease_expires_at <= now,
                    ),
                )
                .order_by(NotificationDelivery.created_at, NotificationDelivery.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )


async def expired_delivery_claims(
    session: TransactionSession, *, now: Any, limit: int
) -> list[NotificationDelivery]:
    return list(
        (
            await session.raw.scalars(
                select(NotificationDelivery)
                .where(
                    NotificationDelivery.status == "queued",
                    NotificationDelivery.outcome == "uncertain",
                    NotificationDelivery.lease_expires_at <= now,
                )
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )


async def get_owned_delivery(
    session: TransactionSession,
    delivery_id: uuid.UUID,
    token: uuid.UUID,
    fence: int,
    *,
    now: Any | None = None,
) -> NotificationDelivery | None:
    statement = select(NotificationDelivery).where(
        NotificationDelivery.id == delivery_id,
        NotificationDelivery.lease_token == token,
        NotificationDelivery.fencing_token == fence,
        NotificationDelivery.status == "queued",
    )
    if now is not None:
        statement = statement.where(NotificationDelivery.lease_expires_at > now)
    return cast(NotificationDelivery | None, await session.raw.scalar(statement.with_for_update()))


async def delivery_context(
    session: TransactionSession, delivery_id: uuid.UUID, *, lock: bool = False
) -> tuple[NotificationDelivery, Notification, User] | None:
    statement = (
        select(NotificationDelivery, Notification, User)
        .join(Notification, Notification.id == NotificationDelivery.notification_id)
        .join(User, User.id == Notification.user_id)
        .where(NotificationDelivery.id == delivery_id)
    )
    if lock:
        statement = statement.with_for_update(of=NotificationDelivery)
    row = (await session.raw.execute(statement)).one_or_none()
    if row is None:
        return None
    delivery, notification, user = row
    return delivery, notification, user


async def find_delivery_operation(
    session: TransactionSession, operation_key: str, *, lock: bool = False
) -> NotificationDelivery | None:
    statement = select(NotificationDelivery).where(
        NotificationDelivery.operation_key == operation_key
    )
    if lock:
        statement = statement.with_for_update()
    return cast(NotificationDelivery | None, await session.raw.scalar(statement))


async def stream_after(
    session: TransactionSession,
    user_id: uuid.UUID,
    sequence: int,
    *,
    limit: int,
) -> list[Notification]:
    return list(
        (
            await session.raw.scalars(
                select(Notification)
                .where(
                    Notification.user_id == user_id,
                    Notification.stream_seq > sequence,
                )
                .order_by(Notification.stream_seq)
                .limit(limit)
            )
        ).all()
    )


async def current_stream_sequence(session: TransactionSession, user_id: uuid.UUID) -> int:
    value = await session.raw.scalar(select(User.notification_stream_seq).where(User.id == user_id))
    return int(value or 0)


async def increment_stream_sequence(session: TransactionSession, user: User) -> int:
    user.notification_stream_seq += 1
    await session.raw.flush()
    return user.notification_stream_seq
