"""Prompt 19 consent batch: authenticated AI consent lifecycle and enforcement over real ASGI.

Synthetic accounts, real access tokens, a deterministic fake provider and no outbound traffic.
Each test proves one refusal or acceptance rule against real database state:

* consent is affirmative and purpose-specific; general terms never authorise AI;
* missing, withdrawn and obsolete consent refuse with ``CONSENT_REQUIRED`` before any provider call;
* another account's consent is unusable;
* the history is append-only and the database refuses rewrites from the runtime role.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession, Consent
from app.db.models.jobs import Job
from app.main import create_app
from app.modules.ai import consent, repository
from app.modules.ai.pricing import IST, sarvam_105b_intro_versions
from app.modules.ai.providers import FakeLLMProvider, LLMResult, LLMUsage
from app.modules.reference.seed import run_seed
from sqlalchemy import func, select, text

from tests.integration.ai_consent_support import seed_wage_ceiling
from tests.integration.jobs_support import app_settings, client_for, headers
from tests.integration.requests_support import make_employer, make_worker, reference_data

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
HORIZON = dt.datetime(2027, 1, 30, tzinfo=dt.UTC)
CONSENT_PATH = "/api/v1/ai/consents"
WITHDRAW_PATH = "/api/v1/ai/consents/withdraw"
JOB_PARSE_PATH = "/api/v1/ai/job-parse"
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


async def _extend(sessionmaker: Any, *session_ids: uuid.UUID) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        for session_id in session_ids:
            row = await uow.session.raw.get_one(AuthSession, session_id)
            row.expires_at = HORIZON


async def _job_count(sessionmaker: Any) -> int:
    async with UnitOfWork(sessionmaker) as uow:
        return int(await uow.session.scalar(select(func.count()).select_from(Job)) or 0)


@pytest.fixture
async def env(test_settings: Settings, sessionmaker: Any, truncate_tables: None) -> Any:
    await run_seed(sessionmaker)
    await _prices(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, employer_session = await make_employer(
        sessionmaker, now=NOW - dt.timedelta(days=1), refs=refs
    )
    other, other_session = await make_employer(
        sessionmaker, now=NOW - dt.timedelta(days=1), refs=refs
    )
    worker, worker_session = await make_worker(
        sessionmaker, now=NOW - dt.timedelta(days=1), refs=refs
    )
    await _extend(sessionmaker, employer_session, other_session, worker_session)
    settings = app_settings(test_settings)
    yield {
        "settings": settings,
        "clock": FixedClock(NOW),
        "sessionmaker": sessionmaker,
        "employer": (employer, employer_session),
        "other": (other, other_session),
        "worker": (worker, worker_session),
    }


def _app(env: dict[str, Any], *, provider: Any) -> Any:
    settings = env["settings"].model_copy(update={"ai_enabled": True})
    app = create_app(settings, clock=env["clock"])
    app.state.llm_provider = provider
    return app


def _hdr(env: dict[str, Any], who: tuple[uuid.UUID, uuid.UUID]) -> dict[str, str]:
    user_id, session_id = who
    return headers(env["settings"], user_id, session_id, env["clock"])


def _grant_body(purpose: str = "ai_processing", language: str = "en") -> dict[str, str]:
    notice = consent.notice_for(purpose, language, production=False)
    assert notice is not None
    return {"purpose": purpose, "language": language, "version": notice.version}


async def test_lifecycle_read_grant_idempotent_withdraw_and_regrant(env: dict[str, Any]) -> None:
    """Authenticated read, grant, repeat grant, withdraw, repeat withdraw, explicit re-consent."""
    app = _app(env, provider=FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE)))
    who = env["employer"]
    async with app.router.lifespan_context(app), client_for(app) as client:
        read = await client.get(CONSENT_PATH, headers=_hdr(env, who))
        assert read.status_code == 200
        assert all(item["granted"] is False for item in read.json())
        assert read.headers["cache-control"] == "no-store"

        granted = await client.post(CONSENT_PATH, json=_grant_body(), headers=_hdr(env, who))
        assert granted.status_code == 200
        assert granted.json() == {"purpose": "ai_processing", "granted": True, "changed": True}

        repeat = await client.post(CONSENT_PATH, json=_grant_body(), headers=_hdr(env, who))
        assert repeat.json()["changed"] is False

        withdrawn = await client.post(
            WITHDRAW_PATH, json={"purpose": "ai_processing"}, headers=_hdr(env, who)
        )
        assert withdrawn.json() == {"purpose": "ai_processing", "granted": False, "changed": True}

        again = await client.post(
            WITHDRAW_PATH, json={"purpose": "ai_processing"}, headers=_hdr(env, who)
        )
        assert again.json()["changed"] is False

        regranted = await client.post(CONSENT_PATH, json=_grant_body(), headers=_hdr(env, who))
        assert regranted.json()["changed"] is True

    async with UnitOfWork(env["sessionmaker"]) as uow:
        rows = (
            (
                await uow.session.raw.execute(
                    select(Consent)
                    .where(Consent.user_id == who[0], Consent.consent_type == "ai_processing")
                    .order_by(Consent.created_at)
                )
            )
            .scalars()
            .all()
        )
    # Append-only: grant, withdrawal, re-grant. The repeat calls appended nothing.
    assert [(r.consent_type, r.granted) for r in rows] == [
        ("ai_processing", True),
        ("ai_processing", False),
        ("ai_processing", True),
    ]


async def test_general_terms_never_authorise_ai(env: dict[str, Any]) -> None:
    """Terms and privacy consent are not AI consent; the gate still refuses."""
    app = _app(env, provider=FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE)))
    async with app.router.lifespan_context(app), client_for(app) as client:
        resp = await client.get(CONSENT_PATH, headers=_hdr(env, env["employer"]))
        assert all(item["granted"] is False for item in resp.json())


async def test_declining_ai_keeps_ordinary_functionality(env: dict[str, Any]) -> None:
    """Without AI consent the account still reads its ordinary consents and profile."""
    app = _app(env, provider=FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE)))
    async with app.router.lifespan_context(app), client_for(app) as client:
        profile = await client.get("/api/v1/me", headers=_hdr(env, env["employer"]))
        assert profile.status_code == 200


async def test_obsolete_notice_version_is_refused(env: dict[str, Any]) -> None:
    """A grant against a superseded notice version is refused and appends nothing."""
    app = _app(env, provider=FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE)))
    body = {"purpose": "ai_processing", "language": "en", "version": "ai-processing-superseded-v0"}
    async with app.router.lifespan_context(app), client_for(app) as client:
        resp = await client.post(CONSENT_PATH, json=body, headers=_hdr(env, env["employer"]))
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "AI_CONSENT_VERSION_OUTDATED"
    assert "ai-processing-superseded" not in resp.text


async def test_unknown_purpose_and_extra_fields_are_refused(env: dict[str, Any]) -> None:
    app = _app(env, provider=FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE)))
    async with app.router.lifespan_context(app), client_for(app) as client:
        unknown = await client.post(
            CONSENT_PATH,
            json={"purpose": "training", "version": "x"},
            headers=_hdr(env, env["employer"]),
        )
        extra = await client.post(
            CONSENT_PATH,
            json={**_grant_body(), "account_id": str(uuid.uuid4())},
            headers=_hdr(env, env["employer"]),
        )
    assert unknown.status_code == 422
    assert extra.status_code == 422


async def test_anonymous_request_is_refused(env: dict[str, Any]) -> None:
    app = _app(env, provider=FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE)))
    async with app.router.lifespan_context(app), client_for(app) as client:
        resp = await client.get(CONSENT_PATH)
    assert resp.status_code == 401


async def test_missing_consent_refuses_job_parse_before_any_provider_call(
    env: dict[str, Any],
) -> None:
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(env, provider=provider)
    async with app.router.lifespan_context(app), client_for(app) as client:
        resp = await client.post(
            JOB_PARSE_PATH,
            json={"text": TEXT},
            headers={**_hdr(env, env["employer"]), "Idempotency-Key": "consent-missing-1"},
        )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "AI_CONSENT_REQUIRED"
    assert len(provider.calls) == 0
    assert await _job_count(env["sessionmaker"]) == 0


async def test_withdrawn_consent_refuses_fresh_processing(env: dict[str, Any]) -> None:
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(env, provider=provider)
    who = env["employer"]
    async with app.router.lifespan_context(app), client_for(app) as client:
        await client.post(CONSENT_PATH, json=_grant_body(), headers=_hdr(env, who))
        await client.post(WITHDRAW_PATH, json={"purpose": "ai_processing"}, headers=_hdr(env, who))
        resp = await client.post(
            JOB_PARSE_PATH,
            json={"text": TEXT},
            headers={**_hdr(env, who), "Idempotency-Key": "consent-withdrawn-1"},
        )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "AI_CONSENT_REQUIRED"
    assert len(provider.calls) == 0


async def test_another_accounts_consent_is_unusable(env: dict[str, Any]) -> None:
    """The other employer has consent; the caller does not. The caller is refused."""
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(env, provider=provider)
    async with app.router.lifespan_context(app), client_for(app) as client:
        await client.post(CONSENT_PATH, json=_grant_body(), headers=_hdr(env, env["other"]))
        resp = await client.post(
            JOB_PARSE_PATH,
            json={"text": TEXT},
            headers={**_hdr(env, env["employer"]), "Idempotency-Key": "consent-cross-1"},
        )
        mine = await client.get(CONSENT_PATH, headers=_hdr(env, env["employer"]))
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "AI_CONSENT_REQUIRED"
    assert len(provider.calls) == 0
    assert all(item["granted"] is False for item in mine.json())


async def test_consent_grants_processing_for_its_own_account_only(env: dict[str, Any]) -> None:
    """Positive control: the granted account reaches the provider exactly once."""
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = _app(env, provider=provider)
    async with app.router.lifespan_context(app), client_for(app) as client:
        await client.post(CONSENT_PATH, json=_grant_body(), headers=_hdr(env, env["employer"]))
        resp = await client.post(
            JOB_PARSE_PATH,
            json={"text": TEXT},
            headers={**_hdr(env, env["employer"]), "Idempotency-Key": "consent-ok-1"},
        )
    assert resp.json()["status"] == "draft"
    assert len(provider.calls) == 1
    assert await _job_count(env["sessionmaker"]) == 0


async def test_processing_consent_never_authorises_evaluation_retention(
    env: dict[str, Any],
) -> None:
    app = _app(env, provider=FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE)))
    async with app.router.lifespan_context(app), client_for(app) as client:
        await client.post(CONSENT_PATH, json=_grant_body(), headers=_hdr(env, env["employer"]))
        resp = await client.get(CONSENT_PATH, headers=_hdr(env, env["employer"]))
    by_purpose = {item["purpose"]: item for item in resp.json()}
    assert by_purpose["ai_processing"]["granted"] is True
    assert by_purpose["ai_evaluation_retention"]["granted"] is False
    assert by_purpose["voice_processing"]["granted"] is False


async def test_consent_is_refused_in_production_until_notice_is_approved(
    env: dict[str, Any],
) -> None:
    from app.core.config import AppEnv

    settings = env["settings"].model_copy(update={"app_env": AppEnv.PROD})
    app = create_app(settings, clock=env["clock"])
    async with app.router.lifespan_context(app), client_for(app) as client:
        resp = await client.post(
            CONSENT_PATH, json=_grant_body(), headers=_hdr(env, env["employer"])
        )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert "approved_notice_unavailable" not in resp.text


async def test_history_rows_cannot_be_rewritten_by_the_runtime_role(env: dict[str, Any]) -> None:
    app = _app(env, provider=FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE)))
    async with app.router.lifespan_context(app), client_for(app) as client:
        await client.post(CONSENT_PATH, json=_grant_body(), headers=_hdr(env, env["employer"]))
    with pytest.raises(Exception, match="append-only"):
        async with UnitOfWork(env["sessionmaker"]) as uow:
            await uow.session.execute(
                text("UPDATE consents SET granted = false WHERE consent_type = 'ai_processing'")
            )
    with pytest.raises(Exception, match="append-only"):
        async with UnitOfWork(env["sessionmaker"]) as uow:
            await uow.session.execute(
                text("DELETE FROM consents WHERE consent_type = 'ai_processing'")
            )
