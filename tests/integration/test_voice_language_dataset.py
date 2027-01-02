"""Batch 19C-3 language dataset executed through the real parse service.

Every scenario runs ``parse_job_text`` with the real Sarvam LLM adapter, a synthetic price
successor, real PostgreSQL and Redis, and the authoritative catalogue. Only the provider
HTTP boundary is mocked, returning the scenario's synthetic structured output. Each scenario
is run at its own controlled reference instant. Assertions read the normalised outcome,
the recorded wire and persisted accounting, and no job is created.
"""

# ruff: noqa: F811
from __future__ import annotations

import datetime as dt
import json
from typing import Any

import pytest
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.gate import AIGate
from app.modules.ai.job_parse import parse_job_text
from app.modules.ai.pricing import IST

from tests.integration.ai_consent_support import quota_redis  # noqa: F401
from tests.integration.jobs_support import reference_data
from tests.integration.voice_e2e_support import (
    Wire,
    add_geography_fixtures,
    business_counts,
    llm_provider,
    llm_response,
    new_employer,
    prepare_catalogue,
)
from tests.integration.voice_language_dataset import SCENARIOS

pytestmark = pytest.mark.integration

ENABLED = AIGate.from_settings(ai_enabled=True, ai_disabled_features="")


def _as_set(values: Any) -> set[str]:
    return {getattr(v, "value", v) for v in values}


@pytest.fixture
async def dataset_env(sessionmaker: Any, truncate_tables: None, quota_redis: Any) -> Any:
    await quota_redis.delete("ai:circuit:sarvam:job_parse")
    yield {"sessionmaker": sessionmaker, "redis": quota_redis}
    await quota_redis.delete("ai:circuit:sarvam:job_parse")


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.id)
async def test_backend_normalisation_for_each_language_scenario(
    dataset_env: Any, scenario: Any
) -> None:
    sm, redis = dataset_env["sessionmaker"], dataset_env["redis"]
    # The synthetic successor is verified on the scenario's own IST date, so the 90-day staleness
    # window never masks a language or extraction outcome. Staleness itself is tested separately.
    await prepare_catalogue(
        sm,
        successor_llm=True,
        successor_verified_on=scenario.reference.astimezone(IST).date(),
    )
    refs = await reference_data(sm)
    await add_geography_fixtures(sm, refs)
    account, _session = await new_employer(sm, refs)

    wire = Wire(lambda _r: llm_response(scenario.provider_output))
    outcome = await parse_job_text(
        sm,
        gate=ENABLED,
        provider=llm_provider(wire),
        account=account[0] if isinstance(account, tuple) else account,
        text=scenario.text,
        key=f"ds-{scenario.id}",
        now=scenario.reference,
        production=False,
        quota_client=redis,
        voice_origin=True,
    )

    # The provider is called exactly once, outside any transaction, with the controlled reference
    # date in the user message (IST day of the logical parse).
    assert wire.count == 1, scenario.id
    assert wire.transaction_open_at_send == [False]
    expected_date = scenario.reference.astimezone(IST).date().isoformat()
    assert f"Reference date (Asia/Kolkata): {expected_date}" in json.dumps(
        json.loads(wire.requests[0].content), ensure_ascii=False
    )

    if scenario.outcome == "manual_fallback":
        assert outcome.status == "manual_fallback", scenario.id
        assert outcome.reason == scenario.reason, scenario.id
        assert outcome.draft is None and outcome.references is None
    else:
        assert outcome.status == "draft", (scenario.id, outcome)
        draft = outcome.draft
        assert draft is not None
        assert draft.status.value == scenario.status, (scenario.id, draft.status)
        assert _as_set(draft.warnings) >= set(scenario.flags), (scenario.id, draft.warnings)
        assert set(draft.missing_fields) >= set(scenario.missing), (
            scenario.id,
            draft.missing_fields,
        )
        assert draft.reference_date.isoformat() == (
            scenario.normalized.get("reference_date", expected_date)
        )
        for key, expected in scenario.normalized.items():
            if key == "reference_date":
                continue
            actual = _normalised_value(draft, key)
            assert actual == expected, (scenario.id, key, actual, expected)
        for field, status in scenario.references.items():
            item = getattr(outcome.references, field)
            assert item.status.value == status, (scenario.id, field, item.status)
            if status not in ("exact", "implied"):
                assert item.id is None, (scenario.id, field, "fabricated identifier")

    # Accounting: one billed parse for every reached provider call; nothing else changed.
    counts = await business_counts(sm)
    assert set(counts.values()) == {0}, (scenario.id, counts)


def _normalised_value(draft: Any, key: str) -> Any:
    if key == "max_hours":
        return draft.max_hours
    if key in ("start_time", "end_time"):
        value = getattr(draft, key)
        return value.isoformat() if value is not None else None
    if key in ("start_date", "end_date"):
        value = getattr(draft, key)
        return value.isoformat() if value is not None else None
    return getattr(draft, key)


async def test_stale_successor_price_fails_closed_for_parse(dataset_env: Any) -> None:
    """A synthetic successor verified more than 90 days before the reference is not admissible.

    Parsing must refuse (no provider call, no spend) while the manual path stays available.
    """
    from app.modules.ai.pricing import PriceUnavailableError

    sm, redis = dataset_env["sessionmaker"], dataset_env["redis"]
    await prepare_catalogue(sm, successor_llm=True, successor_verified_on=dt.date(2027, 1, 2))
    refs = await reference_data(sm)
    await add_geography_fixtures(sm, refs)
    account, _session = await new_employer(sm, refs)
    wire = Wire(lambda _r: llm_response(json.dumps({})))
    stale_now = dt.datetime(2027, 4, 10, 10, 0, tzinfo=IST)  # past 2027-04-02 00:00 IST
    with pytest.raises((PriceUnavailableError, AIUnavailableError)):
        await parse_job_text(
            sm,
            gate=ENABLED,
            provider=llm_provider(wire),
            account=account[0] if isinstance(account, tuple) else account,
            text="Masons, 800 a day, Khordha",
            key="stale-price",
            now=stale_now,
            production=False,
            quota_client=redis,
            voice_origin=True,
        )
    assert wire.count == 0
