"""Prompt 19 §5A/§5B: budget admission, idempotency and reconciliation under real concurrency.

Each coroutine owns its own UnitOfWork (its own PostgreSQL transaction). No sleeps: ordering
comes from the database row locks taken by the admission and reconciliation paths.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.ai import AIReservation
from app.modules.ai import budget, repository
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.pricing import Feature
from sqlalchemy import select

from tests.integration.test_ai_budget import (
    BOUND,
    FP,
    MODEL,
    NOW,
    PER_ATTEMPT,
    PROVIDER,
    _counter,
    _reserve,
    _seed_prices,
)

pytestmark = pytest.mark.integration


def _params(key: str, **overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "key": key,
        "feature": Feature.JOB_PARSE,
        "provider": PROVIDER,
        "model": MODEL,
        "bound": BOUND,
        "max_attempts": 1,
        "now": NOW,
        "enabled": True,
        "intent": FP,
    }
    params.update(overrides)
    return params


async def _admit(sessionmaker: Any, params: dict[str, Any]) -> Any:
    """Return the outcome (result or exception) so ``gather`` keeps every branch."""
    try:
        async with UnitOfWork(sessionmaker) as uow:
            return await budget.reserve(uow.session, **params)
    except Exception as exc:
        return exc


async def test_identical_concurrent_requests_reserve_exactly_once(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    outcomes = await asyncio.gather(*(_admit(sessionmaker, _params("same-key")) for _ in range(6)))
    errors = [o for o in outcomes if isinstance(o, BaseException)]
    assert not errors, errors
    assert len({o["id"] for o in outcomes}) == 1
    assert sum(1 for o in outcomes if not o["replayed"]) == 1
    counter = await _counter(sessionmaker, "global")
    assert counter["reserved"] == PER_ATTEMPT


async def test_concurrent_distinct_requests_never_overspend_the_cap(
    sessionmaker: Any, truncate_tables: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two attempts fit the cap; eight simultaneous admissions must admit exactly two."""
    await _seed_prices(sessionmaker)
    cap = 2 * PER_ATTEMPT
    monkeypatch.setattr(budget, "_limits", lambda feature: {budget.GLOBAL: cap, feature.value: cap})
    outcomes = await asyncio.gather(
        *(_admit(sessionmaker, _params(f"distinct-{i}")) for i in range(8))
    )
    admitted = [o for o in outcomes if isinstance(o, dict)]
    refused = [o for o in outcomes if isinstance(o, AIUnavailableError)]
    assert len(admitted) + len(refused) == 8, outcomes
    assert len(admitted) == 2
    counter = await _counter(sessionmaker, "global")
    assert counter["reserved"] == cap
    assert counter["reserved"] <= counter["limit"]


async def test_concurrent_reconciliation_decides_an_unknown_reservation_once(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    reserved = await _reserve(sessionmaker, key="unknown-race")
    reservation_id = reserved["id"]
    async with UnitOfWork(sessionmaker) as uow:
        row = await repository.reservation_for_update(uow.session, reservation_id)
        row.state = "unknown"
        await uow.session.flush()
        await repository.adjust_counters(
            uow.session,
            row.period_key,
            [budget.GLOBAL, row.feature],
            unknown=row.reserved_micro_inr,  # UNKNOWN is a tag inside reserved, not a move
            now=NOW,
        )

    async def decide(actual: int) -> Any:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                return await budget.reconcile_unknown(
                    uow.session,
                    reservation_id=reservation_id,
                    decision="committed",
                    actual_micro_inr=actual,
                    now=NOW,
                )
        except Exception as exc:
            return exc

    outcomes = await asyncio.gather(decide(10_000), decide(12_000))
    wins = [o for o in outcomes if isinstance(o, dict)]
    losses = [o for o in outcomes if isinstance(o, Conflict)]
    assert len(wins) == 1, outcomes
    assert len(losses) == 1
    assert losses[0].details["reason"] == "not_unknown"

    async with UnitOfWork(sessionmaker) as uow:
        stored = (
            await uow.session.raw.execute(
                select(AIReservation).where(AIReservation.id == reservation_id)
            )
        ).scalar_one()
    assert stored.state == "committed"
    assert stored.actual_micro_inr in (10_000, 12_000)
    counter = await _counter(sessionmaker, "global")
    assert counter["unknown"] == 0
    assert counter["reserved"] == 0
    assert counter["committed"] == stored.actual_micro_inr
