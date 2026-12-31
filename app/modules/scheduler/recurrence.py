"""Daily recurring maintenance occurrence materialization (Prompt 09 section 17).

An ARQ cron tick alone does **not** establish once-per-occurrence execution:
each tick asks this module to materialize the latest due occurrence of every
enabled daily maintenance action as an ordinary ``scheduled_actions`` row whose
durable logical identity is ``{ACTION}:daily:{IST local date}:v1``. Database
uniqueness covers every lifecycle state, so a completed occurrence is never
recreated by another tick, process restart or concurrent materializer.

Catch-up policy (approved decision a): materialize at most the **most recent**
due occurrence per action type. Before today's scheduled time the previous
day's occurrence is the latest due one; after it, today's is. Future
occurrences are never materialized as immediately executable, and an unbounded
historical backlog is never replayed. Older committed actions are preserved.
This bounded rule applies only to recurring maintenance, never to individually
scheduled business deadlines.
"""

from __future__ import annotations

import datetime as dt
import uuid
from zoneinfo import ZoneInfo

from app.core.uow import TransactionSession
from app.db.models.trust_ops import ScheduledAction
from app.modules.scheduler import repository, service
from app.modules.scheduler.contracts import HandlerRegistry
from app.modules.scheduler.manifest import RECURRING, RecurrenceSpec

BUSINESS_TZ = ZoneInfo("Asia/Kolkata")


def occurrence_run_at(ist_date: dt.date, spec: RecurrenceSpec) -> dt.datetime:
    """UTC instant of one occurrence: ``ist_date`` at ``spec.ist_time`` IST."""
    hour, minute = (int(part) for part in spec.ist_time.split(":", 1))
    local = dt.datetime(ist_date.year, ist_date.month, ist_date.day, hour, minute)
    return local.replace(tzinfo=BUSINESS_TZ).astimezone(dt.UTC)


def latest_due_hour(now: dt.datetime) -> dt.datetime:
    """The most recent top-of-hour IST instant at or before ``now`` (hourly catch-up)."""
    local = now.astimezone(BUSINESS_TZ).replace(minute=0, second=0, microsecond=0)
    return local.astimezone(dt.UTC)


def hourly_entity_id(action_type: str, hour_utc: dt.datetime) -> uuid.UUID:
    """Deterministic entity id for one hourly occurrence.

    Per hour, not per day: ``uq_scheduled_actions_active_entity`` allows one pending or running
    action per ``(action_type, entity_id)``, so a shared daily id would block the next hour.
    """
    local = hour_utc.astimezone(BUSINESS_TZ)
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"https://mokama.invalid/scheduler/hourly/{action_type}/{local.strftime('%Y-%m-%dT%H')}",
    )


def hourly_logical_key(action_type: str, hour_utc: dt.datetime, generation: int) -> str:
    local = hour_utc.astimezone(BUSINESS_TZ)
    return f"{action_type}:hourly:{local.strftime('%Y-%m-%dT%H')}:v{generation}"


def latest_due_occurrence(spec: RecurrenceSpec, now: dt.datetime) -> tuple[dt.date, dt.datetime]:
    """The most recent occurrence whose run time is <= ``now`` (due boundary)."""
    now_local = now.astimezone(BUSINESS_TZ)
    today = now_local.date()
    today_run = occurrence_run_at(today, spec)
    if now >= today_run:
        return today, today_run
    yesterday = today - dt.timedelta(days=1)
    return yesterday, occurrence_run_at(yesterday, spec)


async def materialize_due(
    session: TransactionSession,
    *,
    registry: HandlerRegistry,
    now: dt.datetime,
) -> list[ScheduledAction]:
    """Materialize missing latest occurrences; returns newly created rows.

    Idempotent and concurrency-safe: the unique ``logical_key`` decides races,
    and any existing row in any lifecycle state counts as materialized.
    """
    created: list[ScheduledAction] = []
    for spec in RECURRING:
        if registry.get(spec.action_type) is None:
            continue  # never schedule an unimplemented action
        assert spec.recurrence is not None
        if spec.recurrence.hourly:
            run_at = latest_due_hour(now)
            key = hourly_logical_key(spec.action_type, run_at, 1)
            if await repository.existing_occurrence(session, key) is not None:
                continue
            result = await service.schedule(
                session,
                action_type=spec.action_type,
                entity_type="recurring_occurrence",
                entity_id=hourly_entity_id(spec.action_type, run_at),
                run_at=run_at,
                registry=registry,
                payload={},
                logical_key=key,
            )
            if result.created:
                created.append(result.action)
            continue
        ist_date, run_at = latest_due_occurrence(spec.recurrence, now)
        key = service.occurrence_logical_key(spec.action_type, ist_date, 1)
        if await repository.existing_occurrence(session, key) is not None:
            continue
        result = await service.schedule(
            session,
            action_type=spec.action_type,
            entity_type="recurring_occurrence",
            entity_id=occurrence_entity_id(spec.action_type, ist_date),
            run_at=run_at,
            registry=registry,
            payload={},
            logical_key=key,
        )
        if result.created:
            created.append(result.action)
    return created


def occurrence_entity_id(action_type: str, ist_date: dt.date) -> uuid.UUID:
    """Stable deterministic entity id for one recurring occurrence."""
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"https://mokama.invalid/scheduler/occurrence/{action_type}/{ist_date.isoformat()}",
    )
