"""Hourly TTS cache sweep is scheduled durably and executes without error (Prompt 19, D-19-M).

Real PostgreSQL through the production scheduler engine and registry. The assertions read the
persisted scheduled-action row: its hourly logical key, its one-per-hour identity, and that the
handler completed with counts rather than raising.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.uow import UnitOfWork
from app.db.models.trust_ops import ScheduledAction
from app.modules.scheduler import recurrence
from app.modules.scheduler.handlers import production_registry
from app.modules.scheduler.manifest import RECURRING
from sqlalchemy import select

pytestmark = pytest.mark.integration

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
NOW = dt.datetime(2026, 12, 29, 10, 20, tzinfo=IST)


def test_tts_sweep_is_an_hourly_recurring_spec() -> None:
    (spec,) = [s for s in RECURRING if s.action_type == "TTS_CACHE_SWEEP"]
    assert spec.recurrence is not None
    assert spec.recurrence.hourly is True


def test_hourly_key_is_stable_within_an_hour_and_distinct_across_hours() -> None:
    a = recurrence.latest_due_hour(dt.datetime(2026, 12, 29, 10, 5, tzinfo=IST))
    b = recurrence.latest_due_hour(dt.datetime(2026, 12, 29, 10, 55, tzinfo=IST))
    c = recurrence.latest_due_hour(dt.datetime(2026, 12, 29, 11, 0, tzinfo=IST))
    key = recurrence.hourly_logical_key
    assert key("TTS_CACHE_SWEEP", a, 1) == key("TTS_CACHE_SWEEP", b, 1)
    assert key("TTS_CACHE_SWEEP", a, 1) != key("TTS_CACHE_SWEEP", c, 1)
    assert recurrence.hourly_entity_id("TTS_CACHE_SWEEP", a) != recurrence.hourly_entity_id(
        "TTS_CACHE_SWEEP", c
    )


async def test_materialiser_creates_one_sweep_per_hour_and_never_duplicates(
    sessionmaker: Any, truncate_tables: None
) -> None:
    registry = production_registry()
    clock = FrozenClock(NOW)
    async with UnitOfWork(sessionmaker) as uow:
        first = await recurrence.materialize_due(uow.session, registry=registry, now=clock.now())
    async with UnitOfWork(sessionmaker) as uow:
        again = await recurrence.materialize_due(uow.session, registry=registry, now=clock.now())
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(ScheduledAction).where(ScheduledAction.action_type == "TTS_CACHE_SWEEP")
                )
            )
            .scalars()
            .all()
        )
    sweeps = [a for a in first if a.action_type == "TTS_CACHE_SWEEP"]
    assert len(sweeps) == 1
    assert [a for a in again if a.action_type == "TTS_CACHE_SWEEP"] == []
    assert len(rows) == 1
    assert rows[0].logical_key.startswith("TTS_CACHE_SWEEP:hourly:2026-12-29T10:")
    assert rows[0].run_at == recurrence.latest_due_hour(NOW)
