"""Prompt 19 §7/§5E: authenticated job-parse draft route over real ASGI.

Synthetic accounts, real access tokens, a deterministic fake provider and no outbound traffic.
The route returns drafts only and never creates a job. Every non-draft outcome is the localized
AI_UNAVAILABLE fallback, with no internal reason in the envelope.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.db.models.ai import AIAttempt, AIReservation
from app.db.models.identity import AuthSession
from app.db.models.jobs import Job
from app.main import create_app
from app.modules.ai import repository
from app.modules.ai.pricing import IST, sarvam_105b_intro_versions
from app.modules.ai.providers import FakeLLMProvider, LLMResult, LLMUsage
from app.modules.reference.seed import run_seed
from sqlalchemy import func, select

from tests.integration.ai_consent_support import grant_ai, seed_wage_ceiling
from tests.integration.jobs_support import app_settings, client_for, headers
from tests.integration.requests_support import make_employer, make_worker, reference_data

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
HORIZON = dt.datetime(2027, 1, 30, tzinfo=dt.UTC)
PATH = "/api/v1/ai/job-parse"
TEXT = "Need two masons in Bengaluru for tiling work this Friday"
OTHER_TEXT = "Need three masons in Mysuru for tiling work this Friday"  # same length as TEXT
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
COPY = {
    "en": "AI assistance is currently unavailable. Please try again later.",
    "hi": "AI सहायता अभी उपलब्ध नहीं है। कृपया बाद में फिर से प्रयास करें।",
    "or": "ବର୍ତ୍ତମାନ AI ସହାୟତା ଉପଲବ୍ଧ ନାହିଁ। ଦୟାକରି ପରେ ପୁଣି ଚେଷ୍ଟା କରନ୍ତୁ।",
}


class FixedClock:
    def __init__(self, at: dt.datetime) -> None:
        self.at = at

    def now(self) -> dt.datetime:
        return self.at

    async def sleep(self, seconds: float) -> None:
        return None


async def _prices(sessionmaker: Any) -> None:
    await seed_wage_ceiling(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)


async def _extend_sessions(sessionmaker: Any, *session_ids: uuid.UUID) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        for session_id in session_ids:
            row = await uow.session.raw.get_one(AuthSession, session_id)
            row.expires_at = HORIZON


async def _counts(sessionmaker: Any) -> dict[str, int]:
    async with UnitOfWork(sessionmaker) as uow:
        reservations = await uow.session.scalar(select(func.count()).select_from(AIReservation))
        attempts = await uow.session.scalar(select(func.count()).select_from(AIAttempt))
        jobs = await uow.session.scalar(select(func.count()).select_from(Job))
    return {
        "reservations": int(reservations or 0),
        "attempts": int(attempts or 0),
        "jobs": int(jobs or 0),
    }


@pytest.fixture
async def ai_env(test_settings: Settings, sessionmaker: Any, truncate_tables: None) -> Any:
    await run_seed(sessionmaker)
    await _prices(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, employer_session = await make_employer(
        sessionmaker, now=NOW - dt.timedelta(days=1), refs=refs
    )
    worker, worker_session = await make_worker(
        sessionmaker, now=NOW - dt.timedelta(days=1), refs=refs
    )
    other_employer, other_session = await make_employer(
        sessionmaker, now=NOW - dt.timedelta(days=1), refs=refs
    )
    await _extend_sessions(sessionmaker, employer_session, worker_session, other_session)
    # Each employer affirmatively grants AI processing through the production consent service.
    for account in (employer, other_employer):
        await grant_ai(sessionmaker, account=account, now=NOW)
    settings = app_settings(test_settings)
    clock = FixedClock(NOW)
    yield {
        "settings": settings,
        "clock": clock,
        "sessionmaker": sessionmaker,
        "employer": (employer, employer_session),
        "worker": (worker, worker_session),
        "other_employer": (other_employer, other_session),
    }


def _app(env: dict[str, Any], *, enabled: bool, provider: Any) -> Any:
    settings = env["settings"].model_copy(update={"ai_enabled": enabled})
    app = create_app(settings, clock=env["clock"])
    app.state.llm_provider = provider
    return app


def _hdr(env: dict[str, Any], who: tuple[uuid.UUID, uuid.UUID], key: str | None) -> dict[str, str]:
    user_id, session_id = who
    out = headers(env["settings"], user_id, session_id, env["clock"])
    if key is not None:
        out["Idempotency-Key"] = key
    return out


async def test_disabled_ai_returns_localized_unavailable_for_every_locale(ai_env: Any) -> None:
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(ai_env, enabled=False, provider=provider)
    sm = ai_env["sessionmaker"]
    async with app.router.lifespan_context(app), client_for(app) as client:
        for language, expected in COPY.items():
            response = await client.post(
                PATH,
                headers={
                    **_hdr(ai_env, ai_env["employer"], f"ai-disabled-{language}"),
                    "Accept-Language": language,
                },
                json={"text": TEXT},
            )
            assert response.status_code == 503, response.text
            error = response.json()["error"]
            assert error["code"] == "AI_UNAVAILABLE"
            assert error["message"] == expected
            assert error["details"] == {}
            assert "ai_disabled" not in response.text
    assert provider.calls == []
    assert await _counts(sm) == {"reservations": 0, "attempts": 0, "jobs": 0}


async def test_worker_and_anonymous_callers_are_refused(ai_env: Any) -> None:
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(ai_env, enabled=True, provider=provider)
    async with app.router.lifespan_context(app), client_for(app) as client:
        anonymous = await client.post(
            PATH, headers={"Idempotency-Key": "anon-0001"}, json={"text": TEXT}
        )
        assert anonymous.status_code == 401
        worker = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["worker"], "worker-0001"), json={"text": TEXT}
        )
        assert worker.status_code == 403, worker.text
    assert provider.calls == []


async def test_successful_draft_creates_no_job_and_commits_actual_cost(ai_env: Any) -> None:
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(ai_env, enabled=True, provider=provider)
    sm = ai_env["sessionmaker"]
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "draft-0001"), json={"text": TEXT}
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "draft"
    # Superseded four-field draft (Batch 19C-3): the I3 extraction is validated and converted.
    assert body["draft"]["trade_text"] == "mason"
    assert body["draft"]["wage_per_day_paise"] == 80000
    assert body["draft"]["rate_per_hour_paise"] is None
    assert body["draft"]["requested_worker_count"] == 1
    assert body["draft"]["start_date"] == "2027-01-04"
    assert set(body["references"]) >= {"trade", "state", "district", "block", "conflicts"}
    assert response.headers["cache-control"] == "no-store"
    assert len(provider.calls) == 1
    assert await _counts(sm) == {"reservations": 1, "attempts": 1, "jobs": 0}


async def test_identical_replay_reserves_and_submits_once(ai_env: Any) -> None:
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(ai_env, enabled=True, provider=provider)
    sm = ai_env["sessionmaker"]
    async with app.router.lifespan_context(app), client_for(app) as client:
        first = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "replay-0001"), json={"text": TEXT}
        )
        second = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "replay-0001"), json={"text": TEXT}
        )
    assert first.status_code == 200
    # The replay never returns a prior draft and never calls the provider again.
    assert second.status_code == 503, second.text
    assert second.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert "draft" not in second.text
    assert len(provider.calls) == 1
    assert await _counts(sm) == {"reservations": 1, "attempts": 1, "jobs": 0}


async def test_same_key_for_a_different_request_is_refused_not_bound(ai_env: Any) -> None:
    """Same account, key, feature, provider, model, attempts and token-based bound; other text."""
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(ai_env, enabled=True, provider=provider)
    sm = ai_env["sessionmaker"]
    async with app.router.lifespan_context(app), client_for(app) as client:
        await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "collide-0001"), json={"text": TEXT}
        )
        other = await client.post(
            PATH,
            headers=_hdr(ai_env, ai_env["employer"], "collide-0001"),
            json={"text": OTHER_TEXT},
        )
    assert other.status_code == 409, other.text
    assert other.json()["error"]["code"] == "CONFLICT"
    assert len(provider.calls) == 1
    assert await _counts(sm) == {"reservations": 1, "attempts": 1, "jobs": 0}


async def test_different_accounts_with_the_same_raw_key_stay_isolated(ai_env: Any) -> None:
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(ai_env, enabled=True, provider=provider)
    sm = ai_env["sessionmaker"]
    async with app.router.lifespan_context(app), client_for(app) as client:
        mine = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "shared-0001"), json={"text": TEXT}
        )
        theirs = await client.post(
            PATH,
            headers=_hdr(ai_env, ai_env["other_employer"], "shared-0001"),
            json={"text": TEXT},
        )
    assert mine.status_code == 200 and theirs.status_code == 200
    assert mine.json()["draft"] == theirs.json()["draft"]  # each caller gets its own admission
    assert len(provider.calls) == 2
    assert await _counts(sm) == {"reservations": 2, "attempts": 2, "jobs": 0}


async def test_provider_failure_is_the_localized_fallback_without_internal_detail(
    ai_env: Any,
) -> None:
    provider = FakeLLMProvider(LLMResult(text="not json at all", usage=USAGE))
    app = _app(ai_env, enabled=True, provider=provider)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH,
            headers={**_hdr(ai_env, ai_env["employer"], "invalid-0001"), "Accept-Language": "hi"},
            json={"text": TEXT},
        )
    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert error["code"] == "AI_UNAVAILABLE"
    assert error["message"] == COPY["hi"]
    assert error["details"] == {}
    assert "invalid_output" not in response.text
    assert len(provider.calls) == 1


async def test_missing_idempotency_key_is_refused_before_any_admission(ai_env: Any) -> None:
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(ai_env, enabled=True, provider=provider)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], None), json={"text": TEXT}
        )
    assert response.status_code == 400, response.text
    assert provider.calls == []
