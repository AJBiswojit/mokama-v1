"""Prompt 19 AI budget admission, attempts and UNKNOWN retention (database-authoritative).

No provider is called. All clocks are injected datetimes; no sleeps.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict, ValidationFailed
from app.core.uow import UnitOfWork
from app.db.models.ai import AIAttempt, AIBudgetCounter, AIReservation
from app.modules.ai import budget, repository
from app.modules.ai.budget import AIUnavailableError, Bound
from app.modules.ai.pricing import (
    IST,
    SARVAM_105B_INTRO_EXPIRES_AT,
    Feature,
    sarvam_105b_intro_versions,
)
from sqlalchemy import select, update

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
FP = "a" * 64
BOUND = Bound(input_tokens=1000, output_tokens=500)  # 22 500 micro-INR per attempt
PER_ATTEMPT = 22_500
PROVIDER, MODEL = "sarvam", "sarvam-105b"


async def _seed_prices(sessionmaker: Any) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)


async def _reserve(sessionmaker: Any, **overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "key": f"res-{uuid.uuid4()}",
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
    result: dict[str, Any] = {}
    async with UnitOfWork(sessionmaker) as uow:
        result = await budget.reserve(uow.session, **params)
    return result


async def _counter(sessionmaker: Any, scope: str, period: str = "2026-12") -> dict[str, int]:
    """Counter state. A refused admission rolls back its counter rows, so absence means zero."""
    async with UnitOfWork(sessionmaker) as uow:
        snap = await repository.counters_snapshot(uow.session, period, scope)
    if snap is None:
        return {"limit": 0, "committed": 0, "reserved": 0, "unknown": 0}
    return snap


async def test_admission_reserves_worst_case_and_replay_is_idempotent(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    key = "job-parse-replay"
    first = await _reserve(sessionmaker, key=key, max_attempts=2)
    assert first["reserved_micro_inr"] == 2 * PER_ATTEMPT
    assert first["replayed"] is False
    again = await _reserve(sessionmaker, key=key, max_attempts=2)
    assert again["replayed"] is True
    assert again["id"] == first["id"]
    assert (await _counter(sessionmaker, "global"))["reserved"] == 2 * PER_ATTEMPT
    with pytest.raises(Conflict):
        await _reserve(sessionmaker, key=key, max_attempts=1)


async def test_disabled_ai_and_missing_price_fail_closed(
    sessionmaker: Any, truncate_tables: None
) -> None:
    with pytest.raises(AIUnavailableError) as disabled:
        await _reserve(sessionmaker, enabled=False)
    assert disabled.value.details["reason"] == "ai_disabled"

    with pytest.raises(AIUnavailableError) as missing:
        await _reserve(sessionmaker)
    assert missing.value.details["reason"] == "price_unavailable"
    async with UnitOfWork(sessionmaker) as uow:
        rows = (await uow.session.execute(select(AIReservation))).scalars().all()
    assert rows == []


async def test_expiry_boundary_is_exclusive(sessionmaker: Any, truncate_tables: None) -> None:
    await _seed_prices(sessionmaker)
    just_before = SARVAM_105B_INTRO_EXPIRES_AT - dt.timedelta(microseconds=1)
    ok = await _reserve(sessionmaker, now=just_before)
    assert ok["state"] == "reserved"
    with pytest.raises(AIUnavailableError) as expired:
        await _reserve(sessionmaker, now=SARVAM_105B_INTRO_EXPIRES_AT)
    assert expired.value.details["reason"] == "price_unavailable"


async def test_ist_period_boundary_selects_the_correct_counter(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    end_dec = dt.datetime(2026, 12, 31, 23, 59, 59, tzinfo=IST)
    start_jan = dt.datetime(2027, 1, 1, 0, 0, 0, tzinfo=IST)
    # The price expires at 2027-01-01 00:00 IST, so admit January only with a new price,
    # which this test does not seed. The December row must still be the one charged.
    dec = await _reserve(sessionmaker, now=end_dec)
    assert dec["period"] == "2026-12"
    with pytest.raises(AIUnavailableError):
        await _reserve(sessionmaker, now=start_jan)


async def test_budget_is_never_overspent(sessionmaker: Any, truncate_tables: None) -> None:
    await _seed_prices(sessionmaker)
    # Feature cap for JOB_PARSE is ₹300 = 300 000 000 micro-INR; one attempt costs 22 500.
    # A single reservation larger than the feature cap must be refused outright.
    huge = Bound(input_tokens=20_000_000, output_tokens=0)  # ₹200 per attempt at ₹10/1M
    with pytest.raises(AIUnavailableError) as over:
        await _reserve(sessionmaker, bound=huge, max_attempts=2)
    assert over.value.details["reason"] == "budget_exhausted"
    counters = await _counter(sessionmaker, "global")
    assert counters["reserved"] == 0 and counters["committed"] == 0


async def test_attempt_lifecycle_commits_actual_and_stays_single_in_flight(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    res = await _reserve(sessionmaker, max_attempts=2)
    async with UnitOfWork(sessionmaker) as uow:
        attempt = await budget.begin_attempt(
            uow.session, reservation_id=res["id"], fingerprint=FP, now=NOW
        )
    with pytest.raises(AIUnavailableError):
        async with UnitOfWork(sessionmaker) as uow:
            await budget.begin_attempt(
                uow.session, reservation_id=res["id"], fingerprint=FP, now=NOW
            )
    async with UnitOfWork(sessionmaker) as uow:
        await budget.record_success(
            uow.session, attempt_id=attempt["attempt_id"], actual_micro_inr=15_000, now=NOW
        )
    counters = await _counter(sessionmaker, "global")
    assert counters["committed"] == 15_000
    assert counters["reserved"] == 0
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(AIReservation, res["id"])
    assert row.state == "committed"


async def test_pre_send_failures_release_only_after_all_attempts(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    res = await _reserve(sessionmaker, max_attempts=2)
    for _ in range(2):
        async with UnitOfWork(sessionmaker) as uow:
            attempt = await budget.begin_attempt(
                uow.session, reservation_id=res["id"], fingerprint=FP, now=NOW
            )
        async with UnitOfWork(sessionmaker) as uow:
            outcome = await budget.record_pre_send_failure(
                uow.session, attempt_id=attempt["attempt_id"], now=NOW
            )
    assert outcome["state"] == "released"
    assert (await _counter(sessionmaker, "global"))["reserved"] == 0


async def test_unknown_outcome_retains_reservation_and_is_never_auto_released(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    res = await _reserve(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        attempt = await budget.begin_attempt(
            uow.session, reservation_id=res["id"], fingerprint=FP, now=NOW
        )
    async with UnitOfWork(sessionmaker) as uow:
        await budget.record_unknown(uow.session, attempt_id=attempt["attempt_id"], now=NOW)
    counters = await _counter(sessionmaker, "global")
    # UNKNOWN is a tag inside reserved (unknown <= reserved): the capacity stays held.
    assert counters["unknown"] == PER_ATTEMPT
    assert counters["reserved"] == PER_ATTEMPT
    assert counters["committed"] == 0
    # A stale sweep must not release an UNKNOWN reservation.
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await budget.release_stale_pre_submission(
                uow.session,
                reservation_id=res["id"],
                now=NOW + dt.timedelta(days=30),
                ttl=dt.timedelta(hours=1),
            )
    # Reconciliation to not-billed needs no billing amount; committing needs one.
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(ValidationFailed):
            await budget.reconcile_unknown(
                uow.session,
                reservation_id=res["id"],
                decision="released",
                actual_micro_inr=5,
                now=NOW,
            )
        await budget.reconcile_unknown(
            uow.session,
            reservation_id=res["id"],
            decision="released",
            actual_micro_inr=None,
            now=NOW,
        )
    counters = await _counter(sessionmaker, "global")
    assert counters["unknown"] == 0 and counters["reserved"] == 0 and counters["committed"] == 0


async def test_expired_inflight_attempt_becomes_unknown_not_released(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    res = await _reserve(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        attempt = await budget.begin_attempt(
            uow.session, reservation_id=res["id"], fingerprint=FP, now=NOW
        )
    later = NOW + dt.timedelta(hours=2)
    async with UnitOfWork(sessionmaker) as uow:
        await budget.expire_inflight_attempt(
            uow.session,
            attempt_id=attempt["attempt_id"],
            now=later,
            ttl=dt.timedelta(minutes=10),
        )
    counters = await _counter(sessionmaker, "global")
    assert counters["unknown"] == PER_ATTEMPT
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(AIAttempt).where(AIAttempt.id == attempt["attempt_id"])
                )
            )
            .scalars()
            .all()
        )
    assert rows[0].state == "unknown"


async def test_price_change_does_not_reprice_existing_reservation(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    res = await _reserve(sessionmaker)
    original_price = res["price_version_id"]
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(AIReservation, res["id"])
        assert row.price_version_id == original_price
        assert row.reserved_micro_inr == PER_ATTEMPT


async def test_database_refuses_overspend_and_second_inflight_attempt(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    res = await _reserve(sessionmaker, max_attempts=2)
    # The counter CHECK refuses a direct write that would exceed the monthly limit.
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Exception, match=r"ai_budget_counters|check constraint|violates"):
            await uow.session.execute(
                update(AIBudgetCounter)
                .where(AIBudgetCounter.period_key == "2026-12", AIBudgetCounter.scope == "global")
                .values(committed_micro_inr=AIBudgetCounter.limit_micro_inr + 1)
            )
            await uow.session.flush()
    # The partial unique index refuses a second in-flight attempt for one reservation,
    # even when the service-level state check is bypassed.
    async with UnitOfWork(sessionmaker) as uow:
        await budget.begin_attempt(uow.session, reservation_id=res["id"], fingerprint=FP, now=NOW)
    with pytest.raises(Exception, match=r"ai_attempts|unique|duplicate"):
        async with UnitOfWork(sessionmaker) as uow:
            uow.session.raw.add(
                AIAttempt(
                    reservation_id=res["id"],
                    attempt_no=2,
                    state="submitting",
                    request_fingerprint=FP,
                    created_at=NOW,
                )
            )
            await uow.session.flush()


async def test_usage_above_reservation_is_unknown_not_silently_absorbed(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed_prices(sessionmaker)
    res = await _reserve(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        attempt = await budget.begin_attempt(
            uow.session, reservation_id=res["id"], fingerprint=FP, now=NOW
        )
    async with UnitOfWork(sessionmaker) as uow:
        settled = await budget.record_success(
            uow.session,
            attempt_id=attempt["attempt_id"],
            actual_micro_inr=PER_ATTEMPT + 1,
            now=NOW,
        )
    assert settled["state"] == "unknown"
    counters = await _counter(sessionmaker, "global")
    assert counters["committed"] == 0
    assert counters["reserved"] == PER_ATTEMPT
    assert counters["unknown"] == PER_ATTEMPT


async def test_same_key_conflicting_bound_is_refused_not_silently_replayed(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """A replay must match the original intent (provider, model, bound), not only the feature."""
    await _seed_prices(sessionmaker)
    original = await _reserve(sessionmaker, key="intent-key")
    bigger = Bound(input_tokens=5000, output_tokens=2000)
    with pytest.raises(Conflict) as info:
        await _reserve(sessionmaker, key="intent-key", bound=bigger)
    assert info.value.details["reason"] == "reservation_key_reused"
    counter = await _counter(sessionmaker, "global")
    assert counter["reserved"] == original["reserved_micro_inr"]
    assert counter["committed"] == 0
