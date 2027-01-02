# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
"""Prompt 19 Batch 19A: withdrawal and consent concurrency against real PostgreSQL and Redis.

Authorisation boundary (documented in app/modules/ai/consent.py and job_parse.py):

* The account row is the serialisation point. Authorisation takes it FOR SHARE in the transaction
that
  creates the reservation (transaction 1) and again in the transaction that authorises submission
  (transaction 2). Grants and withdrawals take it FOR UPDATE.
* The winner is the transaction that commits first. A withdrawal that commits before transaction 2
  starts refuses the attempt, so no provider call happens. A submission authorisation that commits
  before the withdrawal starts wins: the provider call may proceed, the accounting is kept, and
  every
  later processing attempt is refused.
* No transaction is open during the provider call. The two ordering seams run between commits, in
the
  test task, on their own pooled connections, so each withdrawal is an independent transaction.

Each ordering checks the consent history, the reservation state, the capacity counters, the provider
call count and the quota counter. Synthetic accounts; the fake provider makes no outbound traffic.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from itertools import pairwise
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.errors import AppError
from app.core.uow import UnitOfWork
from app.db.models.ai import AIReservation
from app.db.models.identity import Consent
from app.modules.ai import budget, consent, quota, repository
from app.modules.ai.consent import ConsentRequiredError
from app.modules.ai.gate import AIGate
from app.modules.ai.job_parse import ParseOutcome, parse_job_text
from app.modules.ai.pricing import IST, Feature, sarvam_105b_intro_versions
from app.modules.ai.providers import FakeLLMProvider, LLMResult, LLMUsage
from app.modules.reference.seed import run_seed
from redis.asyncio import Redis
from sqlalchemy import select

from tests.integration.ai_consent_support import grant_ai, quota_redis  # noqa: F401
from tests.integration.requests_support import make_employer, reference_data

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
ENABLED = AIGate.from_settings(ai_enabled=True, ai_disabled_features="")
TEXT = "Need two masons in Bengaluru for tiling work this Friday"
GOOD = (
    '{"title": "Mason for two days", "trade_text": "mason", "job_type": "per_day", '
    '"start_date": "2027-01-04", "end_date": "2027-01-05", "start_time": "09:00", '
    '"end_time": "17:00", "workers_needed": 1, "wage_scope": null, '
    '"wage_per_day_rupees": 800, "rate_per_hour_rupees": null, "max_hours": null, '
    '"location_text": {"state": "Odisha", "district": "Khordha", "block": null, '
    '"locality": null}, "description": "Brick and plaster work at the site", '
    '"language_detected": "en", "missing_fields": [], "uncertain_fields": [], '
    '"confidence": 0.9}'
)
USAGE = LLMUsage(input_tokens=300, cached_input_tokens=0, output_tokens=120)
PURPOSE = consent.PURPOSE_AI_PROCESSING


@pytest.fixture
async def world(test_settings: Settings, sessionmaker: Any, truncate_tables: None) -> Any:
    await run_seed(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)
    refs = await reference_data(sessionmaker)
    account, _session = await make_employer(sessionmaker, now=NOW, refs=refs)
    await grant_ai(sessionmaker, account=account, now=NOW)
    yield {"sessionmaker": sessionmaker, "account": account}


def _clock() -> FrozenClock:
    return FrozenClock(NOW)


async def _withdraw(sessionmaker: Any, account: uuid.UUID) -> dict[str, Any]:
    """A withdrawal in its own transaction on a pooled connection, independent of any request."""
    return await consent.withdraw(
        sessionmaker,
        _clock(),
        account=account,
        purpose=PURPOSE,
        ip_hash="0" * 64,
        agent="synthetic-race-agent",
    )


async def _grant(sessionmaker: Any, account: uuid.UUID) -> dict[str, Any]:
    return await grant_ai(sessionmaker, account=account, now=NOW)


async def _history(sessionmaker: Any, account: uuid.UUID) -> list[tuple[bool, bool]]:
    """(granted, withdrawn) per appended row, in append order, for the processing purpose."""
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.raw.execute(
                    select(Consent)
                    .where(Consent.user_id == account, Consent.consent_type == PURPOSE)
                    .order_by(Consent.created_at, Consent.id)
                )
            )
            .scalars()
            .all()
        )
    return [(row.granted, row.withdrawn_at is not None) for row in rows]


async def _reservations(sessionmaker: Any, account: uuid.UUID) -> list[tuple[str, str | None]]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.raw.execute(
                    select(AIReservation).order_by(AIReservation.created_at, AIReservation.id)
                )
            )
            .scalars()
            .all()
        )
    return [(row.state, row.release_reason) for row in rows]


async def _capacity(sessionmaker: Any) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        snap = await budget.capacity_snapshot(uow.session, now=NOW, feature=Feature.JOB_PARSE)
    return snap


async def _quota_used(client: Redis, account: uuid.UUID) -> int:
    counter, _marker = quota.keys_for(quota.JOB_PARSE_DAILY, account=account, op="x", now=NOW)
    return int(await client.get(counter) or 0)


def _provider() -> FakeLLMProvider:
    return FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))


async def _parse(
    world: dict[str, Any],
    quota_client: Redis,
    provider: FakeLLMProvider,
    key: str,
    **hooks: Any,
) -> ParseOutcome:
    return await parse_job_text(
        world["sessionmaker"],
        gate=ENABLED,
        provider=provider,
        account=world["account"],
        text=TEXT,
        key=key,
        now=NOW,
        production=False,
        quota_client=quota_client,
        **hooks,
    )


# ------------------------------------------------------------------------------- the orderings


async def test_1_withdrawal_before_admission_refuses_with_no_reservation(
    world: dict[str, Any],
    quota_redis: Redis,
) -> None:
    sm, account = world["sessionmaker"], world["account"]
    await _withdraw(sm, account)
    provider = _provider()
    with pytest.raises(ConsentRequiredError) as refused:
        await _parse(world, quota_redis, provider, "race-1")
    assert refused.value.http_status == 403
    assert refused.value.code == "AI_CONSENT_REQUIRED"
    assert await _history(sm, account) == [(True, False), (False, True)]
    assert await _reservations(sm, account) == []
    assert len(provider.calls) == 0
    assert await _quota_used(quota_redis, account) == 0


async def test_2_withdrawal_after_reservation_before_authorisation_releases_and_never_submits(
    world: dict[str, Any],
    quota_redis: Redis,
) -> None:
    """Transaction 1 commits (reservation held); a withdrawal commits; transaction 2 refuses."""
    sm, account = world["sessionmaker"], world["account"]
    before = await _capacity(sm)
    provider = _provider()

    async def withdraw_between() -> None:
        await _withdraw(sm, account)

    with pytest.raises(ConsentRequiredError):
        await _parse(world, quota_redis, provider, "race-2", after_admission=withdraw_between)
    assert len(provider.calls) == 0
    states = await _reservations(sm, account)
    assert states == [("released", "consent_withdrawn_before_submission")]
    # Counters did not exist before the reservation; after the release they hold no money.
    after = await _capacity(sm)
    assert before == {"global": None, "job_parse": None}
    for scope in ("global", "job_parse"):
        assert after[scope] is not None
        assert after[scope]["reserved"] == 0
        assert after[scope]["committed"] == 0
    assert await _quota_used(quota_redis, account) == 0
    assert await _history(sm, account) == [(True, False), (False, True)]


async def test_3_submission_authorisation_before_withdrawal_wins(
    world: dict[str, Any],
    quota_redis: Redis,
) -> None:
    """Transaction 2 commits first; the withdrawal then commits; the submitted work is kept."""
    sm, account = world["sessionmaker"], world["account"]
    provider = _provider()

    async def withdraw_after_authorisation() -> None:
        await _withdraw(sm, account)

    outcome = await _parse(
        world,
        quota_redis,
        provider,
        "race-3",
        after_authorisation=withdraw_after_authorisation,
    )
    assert outcome.status == "draft"
    assert len(provider.calls) == 1
    states = await _reservations(sm, account)
    assert [state for state, _reason in states] == ["committed"]
    assert await _quota_used(quota_redis, account) == 1
    # The authorised work is kept; the withdrawal blocks every later fresh processing attempt.
    with pytest.raises(ConsentRequiredError):
        await _parse(world, quota_redis, provider, "race-3-later")
    assert len(provider.calls) == 1


async def test_4_concurrent_identical_grants_append_exactly_one_row(
    world: dict[str, Any],
) -> None:
    sm, account = world["sessionmaker"], world["account"]
    # Start from a withdrawn state so both grants are real candidates.
    await _withdraw(sm, account)
    results = await asyncio.gather(*(_grant(sm, account) for _ in range(4)))
    assert sum(1 for r in results if r["changed"]) == 1
    assert await _history(sm, account) == [(True, False), (False, True), (True, False)]


async def test_5_concurrent_withdrawals_append_exactly_one_row(world: dict[str, Any]) -> None:
    sm, account = world["sessionmaker"], world["account"]
    results = await asyncio.gather(*(_withdraw(sm, account) for _ in range(4)))
    assert sum(1 for r in results if r["changed"]) == 1
    assert await _history(sm, account) == [(True, False), (False, True)]


async def test_6_withdrawal_then_fresh_explicit_consent_restores_processing(
    world: dict[str, Any],
    quota_redis: Redis,
) -> None:
    sm, account = world["sessionmaker"], world["account"]
    await _withdraw(sm, account)
    fresh = await _grant(sm, account)
    assert fresh["changed"] is True
    assert await _history(sm, account) == [(True, False), (False, True), (True, False)]
    provider = _provider()
    outcome = await _parse(world, quota_redis, provider, "race-6")
    assert outcome.status == "draft"
    assert len(provider.calls) == 1


async def test_7_evaluation_withdrawal_races_grant_history_alternates(
    world: dict[str, Any],
) -> None:
    """Evaluation consent races itself. Retention writes are not built yet (see the status report).

    The invariant checked here is the consent history itself: rows strictly alternate between
    grant and
    withdrawal, and the final state equals the last row, whatever the commit order.
    """
    sm, account = world["sessionmaker"], world["account"]
    purpose = consent.PURPOSE_EVALUATION_RETENTION
    notice = consent.notice_for(purpose, "en", production=False)
    assert notice is not None

    async def grant_eval() -> dict[str, Any]:
        return await consent.grant(
            sm,
            _clock(),
            production=False,
            account=account,
            purpose=purpose,
            language="en",
            version=notice.version,
            ip_hash="0" * 64,
            agent=None,
        )

    async def withdraw_eval() -> dict[str, Any]:
        return await consent.withdraw(
            sm, _clock(), account=account, purpose=purpose, ip_hash="0" * 64, agent=None
        )

    await asyncio.gather(grant_eval(), withdraw_eval(), grant_eval(), withdraw_eval())
    async with UnitOfWork(sm) as uow:
        rows = (
            (
                await uow.session.raw.execute(
                    select(Consent)
                    .where(Consent.user_id == account, Consent.consent_type == purpose)
                    .order_by(Consent.created_at, Consent.id)
                )
            )
            .scalars()
            .all()
        )
    status = await consent.status(sm, account, language="en", production=False)
    kinds = [("grant" if row.granted else "withdraw") for row in rows]
    # Each appended row is a real change: no two adjacent rows of the same kind.
    assert all(a != b for a, b in pairwise(kinds))
    evaluation = next(item for item in status if item["purpose"] == purpose)
    assert evaluation["granted"] is (kinds[-1] == "grant")


async def test_8_racing_withdrawal_and_parse_invariants_hold_in_every_winner(
    test_settings: Settings,
    sessionmaker: Any,
    truncate_tables: None,
    quota_redis: Redis,
) -> None:
    """Real concurrency: a parse and a withdrawal race. Each round, whichever commits first wins.

    Invariants for every round: provider calls equal authorised submissions; a refused round has its
    reservation released and no provider call; no reservation is left in reserved or submitting
    state.
    """
    await run_seed(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)
    refs = await reference_data(sessionmaker)
    for round_no in range(5):
        account, _s = await make_employer(sessionmaker, now=NOW, refs=refs)
        await grant_ai(sessionmaker, account=account, now=NOW)
        world = {"sessionmaker": sessionmaker, "account": account}
        provider = _provider()
        parse_result, _withdrawn = await asyncio.gather(
            _parse(world, quota_redis, provider, f"race-8-{round_no}"),
            _withdraw(sessionmaker, account),
            return_exceptions=True,
        )
        states = await _reservations(sessionmaker, account)
        assert all(state not in {"reserved", "submitting"} for state, _r in states)
        if isinstance(parse_result, ConsentRequiredError):
            assert len(provider.calls) == 0
            assert states == [("released", "consent_withdrawn_before_submission")]
        else:
            assert not isinstance(parse_result, BaseException), parse_result
            assert isinstance(parse_result, ParseOutcome)
            assert parse_result.status == "draft"
            assert len(provider.calls) == 1
            assert [state for state, _r in states] == ["committed"]
        history = await _history(sessionmaker, account)
        assert history[-1] == (False, True)


async def test_9_retry_after_refusal_cannot_authorise_a_second_submission(
    world: dict[str, Any],
    quota_redis: Redis,
) -> None:
    """There is no provider retry in job parsing (max_attempts is 1). A second authorisation on the
    same reservation is refused by the state machine, so a retry can never bypass a withdrawal."""
    sm = world["sessionmaker"]
    provider = _provider()
    outcome = await _parse(world, quota_redis, provider, "race-9")
    assert outcome.status == "draft"
    async with UnitOfWork(sm) as uow:
        reservation = (await uow.session.raw.execute(select(AIReservation))).scalars().first()
    assert reservation is not None
    with pytest.raises(AppError):
        async with UnitOfWork(sm) as uow:
            await budget.begin_attempt(
                uow.session, reservation_id=reservation.id, fingerprint="a" * 64, now=NOW
            )
    assert len(provider.calls) == 1
