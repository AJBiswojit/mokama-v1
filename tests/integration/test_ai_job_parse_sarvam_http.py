"""Authenticated ``POST /api/v1/ai/job-parse`` through the real asynchronous Sarvam adapter.

ASGI requests, real PostgreSQL, real Redis, and a mocked Sarvam HTTP transport. Synthetic
credentials only. The route must return an editable draft and create no job.
"""

# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
from __future__ import annotations

import datetime as dt
import json
from typing import Any

import httpx
from app.core.uow import UnitOfWork
from app.db.models.ai import AIReservation
from app.main import create_app
from app.modules.ai import consent
from app.modules.ai.pricing import IST
from app.modules.ai.sarvam.provider import SarvamJobParseProvider
from app.modules.ai.sarvam.transport import RetryPolicy, SarvamTransport
from sqlalchemy import select

from tests.integration.jobs_support import client_for, headers
from tests.integration.requests_support import make_employer, reference_data
from tests.integration.test_ai_job_parse_http import (  # noqa: F401  (fixture reuse)
    PATH,
    _counts,
    _extend_sessions,
    ai_env,
)

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
BREAKER_KEY = "ai:circuit:sarvam:job_parse"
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
TEXT = "Need two masons in Bengaluru for tiling work this Friday"
PHONE = "+919876543210"


def _ok(content: str = GOOD) -> httpx.Response:
    payload = {
        "id": "chat-synthetic",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 300, "completion_tokens": 120, "total_tokens": 420},
    }
    return httpx.Response(200, content=json.dumps(payload).encode())


class Wire:
    """Records every request that reaches the mocked Sarvam transport."""

    def __init__(self, respond: Any = None) -> None:
        self.requests: list[httpx.Request] = []
        self._respond = respond or (lambda _r: _ok())

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        result = self._respond(request)
        return result


def _provider(wire: Wire) -> SarvamJobParseProvider:
    async def no_sleep(_: float) -> None:
        return None

    transport = SarvamTransport(
        api_key="synthetic-key-not-real",
        transport=httpx.MockTransport(wire),
        retry=RetryPolicy(max_attempts=2),
        sleep=no_sleep,
    )
    return SarvamJobParseProvider(transport)


def _app(env: dict[str, Any], *, enabled: bool, provider: Any) -> Any:
    settings = env["settings"].model_copy(update={"ai_enabled": enabled})
    app = create_app(settings, clock=env["clock"])
    app.state.llm_provider = provider
    return app


def _hdr(env: dict[str, Any], who: tuple[Any, Any], key: str | None) -> dict[str, str]:
    user_id, session_id = who
    out = headers(env["settings"], user_id, session_id, env["clock"])
    if key is not None:
        out["Idempotency-Key"] = key
    return out


async def _state(sessionmaker: Any) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        states = (await uow.session.execute(select(AIReservation.state))).scalars().all()
    counts = await _counts(sessionmaker)
    return {"states": list(states), **counts}


async def test_employer_receives_a_valid_editable_draft_through_v2(ai_env: Any) -> None:
    wire = Wire()
    app = _app(ai_env, enabled=True, provider=_provider(wire))
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "http-draft"), json={"text": TEXT}
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "draft"
    assert body["draft"]["trade_text"] == "mason"
    assert response.headers.get("cache-control") == "no-store"
    assert len(wire.requests) == 1
    assert wire.requests[0].url.path == "/v2/chat/completions"
    state = await _state(ai_env["sessionmaker"])
    assert state["jobs"] == 0  # a draft is never a job
    assert state["states"] == ["committed"]


async def test_worker_and_anonymous_callers_never_reach_the_provider(ai_env: Any) -> None:
    wire = Wire()
    app = _app(ai_env, enabled=True, provider=_provider(wire))
    async with app.router.lifespan_context(app), client_for(app) as client:
        anonymous = await client.post(PATH, json={"text": TEXT})
        worker = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["worker"], "http-worker"), json={"text": TEXT}
        )
    assert anonymous.status_code == 401
    assert worker.status_code == 403
    assert wire.requests == []


async def test_missing_consent_produces_no_provider_submission(ai_env: Any) -> None:
    sessionmaker = ai_env["sessionmaker"]
    refs = await reference_data(sessionmaker)
    account, session_id = await make_employer(
        sessionmaker, now=NOW - dt.timedelta(days=1), refs=refs
    )
    await _extend_sessions(sessionmaker, session_id)
    wire = Wire()
    app = _app(ai_env, enabled=True, provider=_provider(wire))
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH, headers=_hdr(ai_env, (account, session_id), "http-noconsent"), json={"text": TEXT}
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "AI_CONSENT_REQUIRED"
    assert wire.requests == []
    assert (await _state(sessionmaker))["states"] == []


async def test_withdrawn_consent_produces_no_fresh_submission(ai_env: Any) -> None:
    employer, _session = ai_env["employer"]
    await consent.withdraw(
        ai_env["sessionmaker"],
        ai_env["clock"],
        account=employer,
        purpose=consent.PURPOSE_AI_PROCESSING,
        ip_hash="0" * 64,
        agent="synthetic-http",
    )
    wire = Wire()
    app = _app(ai_env, enabled=True, provider=_provider(wire))
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "http-withdrawn"), json={"text": TEXT}
        )
    assert response.status_code == 403
    assert wire.requests == []


async def test_disabled_ai_produces_no_provider_submission(ai_env: Any) -> None:
    wire = Wire()
    app = _app(ai_env, enabled=False, provider=_provider(wire))
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "http-disabled"), json={"text": TEXT}
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert wire.requests == []


async def test_identical_replay_produces_one_economic_submission(ai_env: Any) -> None:
    wire = Wire()
    app = _app(ai_env, enabled=True, provider=_provider(wire))
    async with app.router.lifespan_context(app), client_for(app) as client:
        first = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "http-replay"), json={"text": TEXT}
        )
        second = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "http-replay"), json={"text": TEXT}
        )
    assert first.status_code == 200
    assert second.status_code in {200, 503}
    assert len(wire.requests) == 1


async def test_hostile_model_output_is_rejected_and_creates_no_job(ai_env: Any) -> None:
    hostile = (
        '{"title": "Mason for two days", "trade_text": "mason", "job_type": "per_day", '
        '"start_date": "2027-01-04", "end_date": "2027-01-05", "start_time": "09:00", '
        '"end_time": "17:00", "workers_needed": 1, "wage_scope": null, '
        '"wage_per_day_rupees": 800, "rate_per_hour_rupees": null, "max_hours": null, '
        '"location_text": {"state": "Odisha", "district": "Khordha", "block": null, '
        '"locality": null}, "description": "Brick and plaster work at the site", '
        '"language_detected": "en", "missing_fields": [], "uncertain_fields": [], '
        '"confidence": 0.9, "status": "published"}'
    )
    wire = Wire(lambda _r: _ok(hostile))
    app = _app(ai_env, enabled=True, provider=_provider(wire))
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "http-hostile"), json={"text": TEXT}
        )
    assert response.status_code == 503
    assert "draft" not in response.json()
    assert len(wire.requests) == 1
    state = await _state(ai_env["sessionmaker"])
    assert state["jobs"] == 0
    assert state["states"] == ["committed"]  # billed, and the invalid draft is refused


async def test_sensitive_contact_details_never_reach_the_wire(ai_env: Any) -> None:
    wire = Wire()
    app = _app(ai_env, enabled=True, provider=_provider(wire))
    text = f"Two masons, call {PHONE} for details"
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "http-privacy"), json={"text": text}
        )
    assert response.status_code == 200, response.text
    assert len(wire.requests) == 1
    assert PHONE.encode() not in wire.requests[0].content


async def test_read_timeout_keeps_the_reservation_unknown_and_is_not_repeated(ai_env: Any) -> None:
    def timeout(_r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic read timeout")

    wire = Wire(timeout)
    app = _app(ai_env, enabled=True, provider=_provider(wire))
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH, headers=_hdr(ai_env, ai_env["employer"], "http-timeout"), json={"text": TEXT}
        )
    assert response.status_code == 503
    assert len(wire.requests) == 1
    assert (await _state(ai_env["sessionmaker"]))["states"] == ["unknown"]
