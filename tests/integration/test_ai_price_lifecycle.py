"""Prompt 19 Batch 19C-1 closure §1-§2: price review, replacement and reverification evidence.

Real PostgreSQL (the owner for operator actions, ``mokama_app`` for runtime denials) and real Redis.
Every successor uses a SYNTHETIC test rate. Synthetic rates are never official Sarvam pricing.
The only official STT rate is the catalogue's ₹0.49 per minute, verified 2026-12-29.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import hashlib
import uuid
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.modules.ai import budget, repository
from app.modules.ai.budget import AIUnavailableError, Bound
from app.modules.ai.price_provisioning import (
    catalogue_versions,
    provision_catalogue,
    replace_price,
    reverify_price,
    suspend_price,
)
from app.modules.ai.pricing import (
    IST,
    SARVAM_105B_INTRO_EXPIRES_AT,
    Feature,
    PriceConflictError,
    PriceVersion,
    PriceVersionInvalidError,
    sarvam_105b_intro_versions,
    select_admissible,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.integration.ai_consent_support import quota_redis  # noqa: F401
from tests.integration.test_ai_stt_service import (
    NOW,
    ONE_SECOND_COST,
    RESERVED_BOUND,
    Script,
    _account,
    _ok,
    _provider,
    _quota_used,
    _read_timeout,
    _run,
    _state,
)
from tests.integration.test_honour_merge_gate import _runtime_engine

pytestmark = pytest.mark.integration

# ruff: noqa: F811

CATALOGUE = "sarvam-saaras-v4-stt-payg"
ONE_US = dt.timedelta(microseconds=1)
T0 = NOW  # 2026-12-29 10:00 IST, the verification day
T1 = dt.datetime(2027, 2, 1, 10, 0, tzinfo=IST)  # reverification, before the stale boundary
T2 = dt.datetime(2027, 3, 1, 0, 0, tzinfo=IST)  # synthetic replacement boundary
T3 = dt.datetime(2027, 4, 1, 0, 0, tzinfo=IST)  # second synthetic boundary
STALE = dt.datetime(2027, 3, 29, 0, 0, tzinfo=IST)  # 2026-12-29 + 90 calendar days, IST midnight
SYNTHETIC_RATE = 600_000  # ₹0.60 per minute. SYNTHETIC test rate, not an official price.
SYNTHETIC_RATE_B = 700_000
SYNTHETIC_RATE_C = 800_000
REASON = "Synthetic lifecycle test provenance"


def _intent(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def _provision_a(sessionmaker: Any, at: dt.datetime = T0) -> str:
    async with UnitOfWork(sessionmaker) as uow:
        [result] = await provision_catalogue(
            uow.session,
            catalogue=CATALOGUE,
            verified_on=dt.date(2026, 12, 29),
            now=at,
            reason="Reviewed official pricing page for the lifecycle fixture",
        )
    assert result["state"] == "provisioned"
    return result["price_version_id"]


def _successor(
    *, verified_on: dt.date, effective_from: dt.datetime, rate: int | None = None
) -> PriceVersion:
    [base] = catalogue_versions(CATALOGUE, verified_on=verified_on)
    return dataclasses.replace(
        base,
        effective_from=effective_from,
        rate_micro_inr=base.rate_micro_inr if rate is None else rate,
    )


async def _admitted_id(sessionmaker: Any, at: dt.datetime) -> str:
    """The version the selector admits at ``at``, read from the persisted rows."""
    async with UnitOfWork(sessionmaker) as uow:
        versions = await repository.price_versions_for(
            uow.session, provider="sarvam", model="saaras:v4", feature="stt"
        )
    return str(
        select_admissible(
            versions, provider="sarvam", model="saaras:v4", feature=Feature.STT, at=at
        ).version_id
    )


async def _reserve_at(sessionmaker: Any, at: dt.datetime, key: str) -> dict[str, Any]:
    """Real admission through the budget. The reservation records the price version it used."""
    async with UnitOfWork(sessionmaker) as uow:
        return await budget.reserve(
            uow.session,
            key=key,
            feature=Feature.STT,
            provider="sarvam",
            model="saaras:v4",
            bound=Bound(seconds=1),
            max_attempts=1,
            now=at,
            enabled=True,
            intent=_intent(key),
        )


async def _history(sessionmaker: Any) -> list[dict[str, Any]]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            await uow.session.execute(
                text(
                    "SELECT r.reservation_key, r.price_version_id::text AS price, r.state, "
                    "r.reserved_micro_inr, r.actual_micro_inr, r.authoritative_micro_inr "
                    "FROM ai_reservations r ORDER BY r.reservation_key"
                )
            )
        ).mappings()
        return [dict(row) for row in rows]


async def _closures(sessionmaker: Any) -> list[tuple[str, dt.datetime]]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = await uow.session.execute(
            text(
                "SELECT price_version_id::text, effective_until FROM ai_price_closures "
                "ORDER BY effective_until"
            )
        )
        return [(str(row[0]), row[1]) for row in rows.all()]


async def _version_ids_starting_at(sessionmaker: Any, at: dt.datetime) -> int:
    async with UnitOfWork(sessionmaker) as uow:
        return int(
            await uow.session.scalar(
                text("SELECT count(*) FROM ai_price_versions WHERE effective_from = :at"),
                {"at": at},
            )
        )


# --- §1 and §2 A-F: provision, settle, reverify, replace, selection and history ---------------


async def test_price_is_provisioned_settled_reverified_and_replaced_with_history_intact(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    # A. Initial STT price provisioned successfully.
    price_a = await _provision_a(sessionmaker)

    # B. An operation is admitted and settled against that price.
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="life-b", now=T0
    )
    assert outcome.status == "transcript" and len(script.requests) == 1
    before_history = await _history(sessionmaker)
    assert len(before_history) == 1
    settled = before_history[0]
    assert settled["price"] == price_a and settled["state"] == "committed"
    assert settled["actual_micro_inr"] == ONE_SECOND_COST

    # C. The same rates are reverified through the audited operator action.
    price_c = await _reverify(sessionmaker, predecessor=price_a, at=T1)
    assert price_c != price_a

    # E (first side). Immediately before and at the reverification boundary.
    assert await _admitted_id(sessionmaker, T1 - ONE_US) == price_a
    assert await _admitted_id(sessionmaker, T1) == price_c
    before_reverify_reservation = await _reserve_at(sessionmaker, T1 - ONE_US, "life-e1-before")
    after_reverify_reservation = await _reserve_at(sessionmaker, T1, "life-e1-after")
    assert str(before_reverify_reservation["price_version_id"]) == price_a
    assert str(after_reverify_reservation["price_version_id"]) == price_c

    # D. A different verified price becomes effective at a defined future boundary. SYNTHETIC.
    successor_d = _successor(
        verified_on=dt.date(2027, 2, 1), effective_from=T2, rate=SYNTHETIC_RATE
    )
    async with UnitOfWork(sessionmaker) as uow:
        replaced = await replace_price(
            uow.session,
            predecessor_id=uuid.UUID(price_c),
            successor=successor_d,
            now=T1,
            reason="SYNTHETIC successor rate for the lifecycle test",
        )
    price_d = replaced["price_version_id"]

    # E (second side). New admissions use the correct version on either side of the boundary.
    assert await _admitted_id(sessionmaker, T2 - ONE_US) == price_c
    assert await _admitted_id(sessionmaker, T2) == price_d
    late = await _reserve_at(sessionmaker, T2 - ONE_US, "life-e2-before")
    early = await _reserve_at(sessionmaker, T2, "life-e2-after")
    assert str(late["price_version_id"]) == price_c
    assert str(early["price_version_id"]) == price_d

    # F. Historical attempts and reservations keep their original version and monetary values.
    after_history = await _history(sessionmaker)
    by_key = {row["reservation_key"]: row for row in after_history}
    original = by_key[settled["reservation_key"]]
    assert original["price"] == price_a
    assert original["state"] == "committed"
    assert original["actual_micro_inr"] == settled["actual_micro_inr"]
    assert original["reserved_micro_inr"] == settled["reserved_micro_inr"]
    assert original["authoritative_micro_inr"] == settled["authoritative_micro_inr"]

    # The closures are exactly the two operator actions, each ending one predecessor once.
    assert await _closures(sessionmaker) == [(price_a, T1), (price_c, T2)]


async def _reverify(sessionmaker: Any, *, predecessor: str, at: dt.datetime) -> str:
    successor = _successor(verified_on=dt.date(2027, 2, 1), effective_from=at)
    async with UnitOfWork(sessionmaker) as uow:
        result = await reverify_price(
            uow.session,
            predecessor_id=uuid.UUID(predecessor),
            successor=successor,
            now=at,
            reason="Re-reviewed the official pricing page",
        )
    assert result["state"] == "reverified"
    return result["price_version_id"]


async def test_reverification_refuses_changed_rates_and_older_verification(
    sessionmaker: Any, truncate_tables: None
) -> None:
    price_a = await _provision_a(sessionmaker)
    changed = _successor(verified_on=dt.date(2027, 2, 1), effective_from=T1, rate=SYNTHETIC_RATE)
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(PriceConflictError, match="reverification_rates_differ_use_replace"):
            await reverify_price(
                uow.session,
                predecessor_id=uuid.UUID(price_a),
                successor=changed,
                now=T1,
                reason="Attempted silent rate change",
            )
    same_day = _successor(verified_on=dt.date(2026, 12, 29), effective_from=T1)
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(PriceVersionInvalidError, match="reverification_must_be_newer"):
            await reverify_price(
                uow.session,
                predecessor_id=uuid.UUID(price_a),
                successor=same_day,
                now=T1,
                reason="Attempted older verification",
            )
    assert await _closures(sessionmaker) == []  # nothing was closed by a refused action


# --- §2 G: no overlapping effective versions, including concurrent operator actions ----------


async def test_no_overlap_under_sequential_or_concurrent_operator_actions(
    sessionmaker: Any, truncate_tables: None
) -> None:
    price_a = await _provision_a(sessionmaker)
    price_c = await _reverify(sessionmaker, predecessor=price_a, at=T1)
    successor_d = _successor(
        verified_on=dt.date(2027, 2, 1), effective_from=T2, rate=SYNTHETIC_RATE
    )
    async with UnitOfWork(sessionmaker) as uow:
        replaced = await replace_price(
            uow.session,
            predecessor_id=uuid.UUID(price_c),
            successor=successor_d,
            now=T1,
            reason="SYNTHETIC successor rate for the overlap test",
        )
    price_d = uuid.UUID(replaced["price_version_id"])

    # Sequential: a raw overlapping row is refused by the database, while D is open.
    overlapping = _successor(
        verified_on=dt.date(2027, 2, 1), effective_from=T2 + dt.timedelta(days=1), rate=1
    )
    with pytest.raises(DBAPIError, match="overlapping AI price versions"):
        async with UnitOfWork(sessionmaker) as uow:
            await repository.insert_price_version(uow.session, overlapping)

    # Concurrent: two operator actions race to replace the same predecessor at the same boundary.
    async def act(rate: int) -> object:
        successor = _successor(verified_on=dt.date(2027, 2, 1), effective_from=T3, rate=rate)
        try:
            async with UnitOfWork(sessionmaker) as uow:
                return await replace_price(
                    uow.session,
                    predecessor_id=price_d,
                    successor=successor,
                    now=T1,
                    reason="Concurrent operator action",
                )
        except PriceConflictError as exc:
            return exc

    results = await asyncio.wait_for(
        asyncio.gather(act(SYNTHETIC_RATE_B), act(SYNTHETIC_RATE_C)), 30
    )
    winners = [r for r in results if isinstance(r, dict)]
    refusals = [r for r in results if isinstance(r, PriceConflictError)]
    assert len(winners) == 1 and len(refusals) == 1
    assert await _version_ids_starting_at(sessionmaker, T3) == 1
    assert [closed for closed, _at in await _closures(sessionmaker)].count(str(price_d)) == 1


# --- §2 H: an unauthorised runtime identity cannot replace, reverify or rewrite history -------


async def _runtime_denied(
    engine: Any, statement: str, params: dict[str, Any] | None = None
) -> None:
    with pytest.raises(DBAPIError, match="permission denied"):
        async with engine.begin() as connection:
            await connection.execute(text(statement), params or {})


async def test_runtime_identity_cannot_replace_reverify_suspend_or_rewrite_price_history(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    price_a = await _provision_a(sessionmaker)
    owner_engine, runtime_engine, _password = await _runtime_engine(test_database_url)
    try:
        runtime = async_sessionmaker_for(runtime_engine)
        async with runtime_engine.connect() as connection:
            row = (await connection.execute(text("SELECT current_user, session_user"))).one()
        assert row[0] == "mokama_app" and row[1] == "mokama_app"

        # The runtime may read the price history and closures (its legitimate read path).
        async with runtime_engine.connect() as connection:
            read = (
                await connection.execute(
                    text(
                        "SELECT (SELECT count(*) FROM ai_price_versions), "
                        "(SELECT count(*) FROM ai_price_closures)"
                    )
                )
            ).one()
        assert read == (1, 0)

        # Every direct write path is refused by privilege, each in its own transaction.
        await _runtime_denied(
            runtime_engine,
            "INSERT INTO ai_price_closures (price_version_id, effective_until, reason) "
            "VALUES (CAST(:p AS uuid), '2027-02-01T10:00:00+05:30', 'runtime')",
            {"p": price_a},
        )
        await _runtime_denied(
            runtime_engine, "UPDATE ai_price_closures SET reason = 'runtime rewrite'"
        )
        await _runtime_denied(runtime_engine, "DELETE FROM ai_price_closures")
        await _runtime_denied(
            runtime_engine, "UPDATE ai_price_versions SET source_url = 'https://runtime.example'"
        )
        await _runtime_denied(runtime_engine, "DELETE FROM ai_price_versions")

        # The operator functions, run under the runtime identity, fail at the first write.
        successor = _successor(verified_on=dt.date(2027, 2, 1), effective_from=T1, rate=1)
        with pytest.raises(DBAPIError, match="permission denied"):
            async with UnitOfWork(runtime) as uow:
                await replace_price(
                    uow.session,
                    predecessor_id=uuid.UUID(price_a),
                    successor=successor,
                    now=T1,
                    reason="Runtime attempt",
                )
        with pytest.raises(DBAPIError, match="permission denied"):
            async with UnitOfWork(runtime) as uow:
                await suspend_price(
                    uow.session, predecessor_id=uuid.UUID(price_a), now=T1, reason="Runtime"
                )
    finally:
        await runtime_engine.dispose()
        await owner_engine.dispose()

    # Nothing changed: no closure, no successor, the original window is intact.
    assert await _closures(sessionmaker) == []
    assert await _version_ids_starting_at(sessionmaker, T1) == 0


def async_sessionmaker_for(engine: Any) -> Any:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(engine, expire_on_commit=False)


# --- Stale boundary: zero provider submissions, existing obligations and reconciliation -----


async def test_stale_price_refuses_admission_with_zero_wire_calls_and_no_leaked_quota(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _provision_a(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())
    with pytest.raises(AIUnavailableError) as refused:
        await _run(
            sessionmaker,
            quota_redis,
            _provider(script),
            account=account,
            key="stale-admit",
            now=STALE,
        )
    assert refused.value.details["reason"] == "price_unavailable"
    assert script.requests == []
    assert await _quota_used(quota_redis, account) == (0, 0)  # refunded, nothing leaked
    assert (await _state(sessionmaker))["reservations"] == []


async def test_staleness_keeps_existing_accounting_and_reconciliation_possible(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _provision_a(sessionmaker)
    account = await _account(sessionmaker)
    committed_script = Script(lambda _r: _ok())
    await _run(
        sessionmaker,
        quota_redis,
        _provider(committed_script),
        account=account,
        key="stale-ok",
        now=T0,
    )

    unknown = await _run(
        sessionmaker,
        quota_redis,
        _provider(Script(_read_timeout)),
        account=account,
        key="stale-unknown",
        now=T0,
    )
    assert unknown.reason == "unknown_outcome"
    before = await _history(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        unknown_id = await uow.session.scalar(
            text("SELECT id FROM ai_reservations WHERE state = 'unknown'")
        )

    later = STALE + dt.timedelta(days=1)  # the price is stale now
    assert await _admitted_id_or_none(sessionmaker, later) is None
    # Existing accounting is unchanged by staleness.
    assert await _history(sessionmaker) == before
    # Reconciliation still works after staleness. It uses the stored amounts, not admissibility.
    async with UnitOfWork(sessionmaker) as uow:
        await budget.reconcile_unknown(
            uow.session,
            reservation_id=unknown_id,
            decision="committed",
            actual_micro_inr=ONE_SECOND_COST,
            now=later,
        )
    async with UnitOfWork(sessionmaker) as uow:
        resolved = (
            await uow.session.execute(
                text(
                    "SELECT state, actual_micro_inr, authoritative_micro_inr, reserved_micro_inr "
                    "FROM ai_reservations WHERE id = :id"
                ),
                {"id": unknown_id},
            )
        ).one()
    assert resolved.state == "committed"
    assert resolved.authoritative_micro_inr == ONE_SECOND_COST
    assert resolved.reserved_micro_inr == RESERVED_BOUND
    # The earlier confirmed reservation is untouched by staleness and by the later reconciliation.
    now_rows = await _history(sessionmaker)
    committed = [row for row in now_rows if row["state"] == "committed"]
    assert len(committed) == 2
    assert {row["actual_micro_inr"] for row in committed} == {ONE_SECOND_COST}


async def _admitted_id_or_none(sessionmaker: Any, at: dt.datetime) -> str | None:
    try:
        return await _admitted_id(sessionmaker, at)
    except Exception:
        return None


# --- Database window and Python window agree on every instant that matters ------------------


async def test_database_window_matches_the_python_effective_end(
    sessionmaker: Any, truncate_tables: None
) -> None:
    price_a = await _provision_a(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)
    price_c = await _reverify(sessionmaker, predecessor=price_a, at=T1)

    async with UnitOfWork(sessionmaker) as uow:
        db_rows = (
            await uow.session.execute(
                text(
                    "SELECT p.id::text, LEAST(COALESCE(p.expires_at, 'infinity'::timestamptz), "
                    "(p.verified_on + 90)::timestamp AT TIME ZONE 'Asia/Kolkata', "
                    "COALESCE((SELECT c.effective_until FROM ai_price_closures c "
                    "WHERE c.price_version_id = p.id), 'infinity'::timestamptz)) AS db_end "
                    "FROM ai_price_versions p"
                )
            )
        ).all()
        python_versions: dict[str, PriceVersion] = {}
        for provider, model, feature in (
            ("sarvam", "saaras:v4", "stt"),
            ("sarvam", "sarvam-105b", "job_parse"),
            ("sarvam", "sarvam-105b", "dispute_summary"),
        ):
            for version in await repository.price_versions_for(
                uow.session, provider=provider, model=model, feature=feature
            ):
                python_versions[version.version_id] = version

    # Four windows: the STT original and its reverification, and the two introductory features.
    assert len(db_rows) == 4 and len(python_versions) == 4
    for version_id, db_end in db_rows:
        assert python_versions[version_id].effective_end() == db_end
    # The original STT window ends at the reverification instant (its closure), not its stale date.
    assert python_versions[price_a].effective_end() == T1
    # The reverification was verified 2027-02-01, so its own stale boundary is 90 days later.
    assert python_versions[price_c].effective_end() == dt.datetime(2027, 5, 2, tzinfo=IST)
    # The introductory explicit expiry wins over its later stale boundary.
    intro = [v for v in python_versions.values() if v.model == "sarvam-105b"]
    assert {v.effective_end() for v in intro} == {SARVAM_105B_INTRO_EXPIRES_AT}
