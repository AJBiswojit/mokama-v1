"""Prompt 19 Batch 19A: optional AI evaluation retention and deletion, real PostgreSQL.

Every time-dependent rule runs on an injected FrozenClock. Nothing waits for a wall-clock period.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.uow import UnitOfWork
from app.db.models.ai import AIEvaluationRecord
from app.modules.ai import budget, consent, repository, retention
from app.modules.ai.consent import ConsentRequiredError
from app.modules.ai.pricing import IST, Feature, sarvam_105b_intro_versions
from app.modules.reference.seed import run_seed
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from tests.integration.ai_consent_support import grant_ai
from tests.integration.requests_support import make_employer, reference_data

pytestmark = pytest.mark.integration

START = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
EVAL = consent.PURPOSE_EVALUATION_RETENTION
NOTE = "Worker was on time. Call 9876543210 to confirm the shift at 9:00 AM."


@pytest.fixture
async def people(sessionmaker: Any, truncate_tables: None) -> Any:
    await run_seed(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)
    refs = await reference_data(sessionmaker)
    account, _s = await make_employer(sessionmaker, now=START, refs=refs)
    other, _s2 = await make_employer(sessionmaker, now=START, refs=refs)
    yield {"sessionmaker": sessionmaker, "account": account, "other": other}


async def _grant_eval(sm: Any, account: uuid.UUID, clock: FrozenClock) -> None:
    notice = consent.notice_for(EVAL, "en", production=False)
    assert notice is not None
    await consent.grant(
        sm,
        clock,
        production=False,
        account=account,
        purpose=EVAL,
        language="en",
        version=notice.version,
        ip_hash="0" * 64,
        agent=None,
    )


async def _rows(sm: Any) -> list[AIEvaluationRecord]:
    async with UnitOfWork(sm) as uow:
        rows = (await uow.session.raw.execute(select(AIEvaluationRecord))).scalars().all()
    return list(rows)


async def test_evaluation_retention_requires_its_own_affirmative_consent(people: Any) -> None:
    sm, account = people["sessionmaker"], people["account"]
    clock = FrozenClock(START)
    with pytest.raises(ConsentRequiredError):
        await retention.store_evaluation(sm, clock, account=account, content=NOTE, production=False)
    assert await _rows(sm) == []
    # Processing consent never authorises evaluation retention.
    await grant_ai(sm, account=account, purpose=consent.PURPOSE_AI_PROCESSING, now=START)
    with pytest.raises(ConsentRequiredError):
        await retention.store_evaluation(sm, clock, account=account, content=NOTE, production=False)
    assert await _rows(sm) == []


async def test_stored_content_is_redacted_bound_to_version_and_capped_at_180_days(
    people: Any,
) -> None:
    sm, account = people["sessionmaker"], people["account"]
    clock = FrozenClock(START)
    await _grant_eval(sm, account, clock)
    stored = await retention.store_evaluation(
        sm, clock, account=account, content=NOTE, production=False
    )
    rows = await _rows(sm)
    assert len(rows) == 1
    row = rows[0]
    assert row.redacted_text is not None
    assert "9876543210" not in row.redacted_text
    assert "9:00 AM" in row.redacted_text  # structured work detail is preserved
    notice = consent.notice_for(EVAL, "en", production=False)
    assert notice is not None
    assert row.consent_version == notice.version
    assert row.expires_at - row.created_at == retention.MAX_RETENTION == dt.timedelta(days=180)
    assert stored["expires_at"] == row.expires_at


async def test_database_refuses_a_window_longer_than_180_days(people: Any) -> None:
    sm, account = people["sessionmaker"], people["account"]
    with pytest.raises(DBAPIError, match="ck_ai_evaluation_retention_window"):
        async with UnitOfWork(sm) as uow:
            uow.session.raw.add(
                AIEvaluationRecord(
                    account_id=account,
                    consent_version="v",
                    redacted_text="x",
                    created_at=START,
                    expires_at=START + dt.timedelta(days=181),
                    deleted_at=None,
                )
            )
            await uow.session.flush()


async def test_expired_content_is_unavailable_before_any_sweep(people: Any) -> None:
    sm, account, other = people["sessionmaker"], people["account"], people["other"]
    clock = FrozenClock(START)
    await _grant_eval(sm, account, clock)
    await retention.store_evaluation(sm, clock, account=account, content=NOTE, production=False)
    clock.set(START + dt.timedelta(days=179, hours=23))
    assert len(await retention.readable(sm, clock, account=account)) == 1
    clock.set(START + dt.timedelta(days=180))
    assert await retention.readable(sm, clock, account=account) == []
    # Still stored until the sweep runs, but never readable and never another account's.
    assert await retention.readable(sm, clock, account=other) == []


async def test_sweep_deletes_idempotently_and_leaves_balances_untouched(people: Any) -> None:
    sm, account = people["sessionmaker"], people["account"]
    clock = FrozenClock(START)
    await _grant_eval(sm, account, clock)
    await retention.store_evaluation(sm, clock, account=account, content=NOTE, production=False)
    async with UnitOfWork(sm) as uow:
        before = await budget.capacity_snapshot(uow.session, now=START, feature=Feature.JOB_PARSE)
    clock.set(START + dt.timedelta(days=181))
    assert await retention.purge_expired(sm, clock) == 1
    assert await retention.purge_expired(sm, clock) == 0  # idempotent: nothing left to delete
    rows = await _rows(sm)
    assert len(rows) == 1  # the minimal tombstone remains
    assert rows[0].redacted_text is None
    assert rows[0].deleted_at is not None
    async with UnitOfWork(sm) as uow:
        after = await budget.capacity_snapshot(uow.session, now=START, feature=Feature.JOB_PARSE)
    assert after == before


async def test_deleted_text_cannot_be_restored_or_removed_by_row(people: Any) -> None:
    sm, account = people["sessionmaker"], people["account"]
    clock = FrozenClock(START)
    await _grant_eval(sm, account, clock)
    await retention.store_evaluation(sm, clock, account=account, content=NOTE, production=False)
    with pytest.raises(DBAPIError, match="change only by deletion"):
        async with UnitOfWork(sm) as uow:
            await uow.session.raw.execute(
                text("UPDATE ai_evaluation_records SET redacted_text = 'restored'")
            )
    with pytest.raises(DBAPIError, match="not deleted by row"):
        async with UnitOfWork(sm) as uow:
            await uow.session.raw.execute(text("DELETE FROM ai_evaluation_records"))
    async with UnitOfWork(sm) as uow:
        count = await uow.session.scalar(select(func.count()).select_from(AIEvaluationRecord))
    assert int(count or 0) == 1


async def test_withdrawal_prevents_new_retention_but_not_the_existing_schedule(
    people: Any,
) -> None:
    sm, account = people["sessionmaker"], people["account"]
    clock = FrozenClock(START)
    await _grant_eval(sm, account, clock)
    await retention.store_evaluation(sm, clock, account=account, content=NOTE, production=False)
    await consent.withdraw(sm, clock, account=account, purpose=EVAL, ip_hash="0" * 64, agent=None)
    with pytest.raises(ConsentRequiredError):
        await retention.store_evaluation(sm, clock, account=account, content=NOTE, production=False)
    assert len(await _rows(sm)) == 1


async def test_evaluation_withdrawal_racing_retention_never_stores_after_the_withdrawal(
    people: Any,
) -> None:
    """Real concurrency. Whichever commits first decides.

    Afterwards no new retention is possible.
    """
    sm, account = people["sessionmaker"], people["account"]
    clock = FrozenClock(START)
    await _grant_eval(sm, account, clock)

    async def store() -> str:
        try:
            await retention.store_evaluation(
                sm, clock, account=account, content=NOTE, production=False
            )
            return "stored"
        except ConsentRequiredError:
            return "refused"

    async def withdraw() -> None:
        await consent.withdraw(
            sm, clock, account=account, purpose=EVAL, ip_hash="0" * 64, agent=None
        )

    outcome, _ = await asyncio.gather(store(), withdraw())
    stored_rows = len(await _rows(sm))
    assert stored_rows == (1 if outcome == "stored" else 0)
    # After the withdrawal has committed, retention is refused for every later attempt.
    with pytest.raises(ConsentRequiredError):
        await retention.store_evaluation(sm, clock, account=account, content=NOTE, production=False)
    assert len(await _rows(sm)) == stored_rows


async def test_concurrent_sweeps_delete_each_record_once(people: Any) -> None:
    sm, account = people["sessionmaker"], people["account"]
    clock = FrozenClock(START)
    await _grant_eval(sm, account, clock)
    for index in range(5):
        clock.set(START + dt.timedelta(minutes=index))
        await retention.store_evaluation(
            sm, clock, account=account, content=f"{NOTE} {index}", production=False
        )
    clock.set(START + dt.timedelta(days=181))
    counts = await asyncio.gather(*(retention.purge_expired(sm, clock) for _ in range(3)))
    assert sum(counts) == 5
