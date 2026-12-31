"""Prompt 19 Batch 19C-2: authenticated POST /api/v1/ai/tts over real ASGI.

Real PostgreSQL, Redis, private local storage and the real request pipeline. The provider is the
real ``SarvamTtsProvider`` on an injected httpx ``MockTransport``, so no network leaves the process.
Assertions read persisted state, the wire count, the stored object and the response headers.
"""

# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
from __future__ import annotations

import base64
import datetime as dt
import json
import uuid
from typing import Any

import httpx
import pytest
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.main import create_app
from app.modules.ai import consent
from app.modules.ai.price_provisioning import provision_catalogue
from app.modules.ai.pricing import IST
from app.modules.ai.sarvam.provider import SarvamTtsProvider
from app.modules.ai.sarvam.transport import RetryPolicy, SarvamTransport
from app.modules.reference.seed import run_seed
from sqlalchemy import text

from tests.integration.ai_consent_support import grant_ai, quota_redis  # noqa: F401
from tests.integration.jobs_support import app_settings, client_for, headers
from tests.integration.requests_support import make_employer, reference_data
from tests.integration.test_ai_tts_service import _notification
from tests.unit.speech_fixtures import wav_bytes

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
PATH = "/api/v1/ai/tts"
TTS_BREAKER_KEY = "ai:circuit:sarvam:tts"
GLOBAL_LEASE_KEY = "ai:stt-lease:global"
HOUR_KEY_PREFIX = "ai:quota:tts"


class FixedClock:
    def __init__(self, at: dt.datetime) -> None:
        self._at = at

    def now(self) -> dt.datetime:
        return self._at

    async def sleep(self, seconds: float) -> None:
        return None


class Script:
    """Per-wire-attempt behaviour: records each request and answers with a base64 WAV."""

    def __init__(self, audio: bytes | None = None, status: int = 200) -> None:
        self.audio = audio if audio is not None else wav_bytes(8_000)
        self.status = status
        self.requests: list[dict[str, Any]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        if self.status != 200:
            return httpx.Response(self.status, content=b'{"error":"synthetic"}')
        body = {"request_id": "synthetic", "audios": [base64.b64encode(self.audio).decode()]}
        return httpx.Response(200, content=json.dumps(body).encode())


def _provider(script: Script) -> SarvamTtsProvider:
    async def no_sleep(_: float) -> None:
        return None

    transport = SarvamTransport(
        api_key="synthetic-key-not-real",
        transport=httpx.MockTransport(script),
        retry=RetryPolicy(max_attempts=2, backoff_seconds=0.0),
        sleep=no_sleep,
    )
    return SarvamTtsProvider(transport)


async def _provision(sessionmaker: Any) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        await provision_catalogue(
            uow.session,
            catalogue="sarvam-bulbul-v3-tts-payg",
            verified_on=dt.date(2026, 12, 29),
            now=NOW,
            reason="Synthetic HTTP fixture provenance",
        )


async def _extend(sessionmaker: Any, *session_ids: uuid.UUID) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        from app.db.models.identity import AuthSession

        for sid in session_ids:
            row = await uow.session.raw.get(AuthSession, sid)
            assert row is not None
            row.expires_at = NOW + dt.timedelta(days=30)


async def _new_account(
    sessionmaker: Any, refs: dict[str, uuid.UUID], *, voice: bool
) -> tuple[Any, Any]:
    account, session_id = await make_employer(sessionmaker, now=NOW, refs=refs)
    await _extend(sessionmaker, session_id)
    await grant_ai(sessionmaker, account=account, now=NOW)
    if voice:
        await grant_ai(
            sessionmaker, account=account, purpose=consent.PURPOSE_VOICE_PROCESSING, now=NOW
        )
    return account, session_id


@pytest.fixture
async def tts_env(
    test_settings: Settings,
    sessionmaker: Any,
    truncate_tables: None,
    quota_redis: Any,
    tmp_path: Any,
) -> Any:
    await quota_redis.delete(TTS_BREAKER_KEY, GLOBAL_LEASE_KEY)
    await run_seed(sessionmaker)
    await _provision(sessionmaker)
    refs = await reference_data(sessionmaker)
    owner, owner_session = await _new_account(sessionmaker, refs, voice=True)
    other, other_session = await _new_account(sessionmaker, refs, voice=True)
    settings = app_settings(test_settings).model_copy(
        update={"ai_enabled": True, "ai_disabled_features": ""}
    )
    yield {
        "settings": settings,
        "clock": FixedClock(NOW),
        "sessionmaker": sessionmaker,
        "redis": quota_redis,
        "owner": (owner, owner_session),
        "other": (other, other_session),
        "refs": refs,
        "storage_root": tmp_path,
    }
    await quota_redis.delete(TTS_BREAKER_KEY, GLOBAL_LEASE_KEY)


def _app(env: dict[str, Any], script: Script | None, *, enabled: bool = True) -> Any:
    settings = env["settings"].model_copy(update={"ai_enabled": enabled})
    app = create_app(settings, clock=env["clock"])
    app.state.tts_provider = _provider(script or Script())
    app.state.redis = env["redis"]
    app.state.private_storage = None  # built from settings, as in production
    return app


def _auth(env: dict[str, Any], who: tuple[uuid.UUID, uuid.UUID], key: str | None) -> dict[str, str]:
    user_id, session_id = who
    out = headers(env["settings"], user_id, session_id, env["clock"])
    if key is not None:
        out["Idempotency-Key"] = f"synthetic-{key}"
    return out


async def _post(
    client: httpx.AsyncClient, auth: dict[str, str], notification: uuid.UUID
) -> httpx.Response:
    return await client.post(PATH, headers=auth, json={"notification_id": str(notification)})


async def _tts_rows(sessionmaker: Any) -> list[dict[str, Any]]:
    async with UnitOfWork(sessionmaker) as uow:
        result = await uow.session.execute(
            text("SELECT status, deletion_state, storage_key FROM ai_tts_audio ORDER BY created_at")
        )
        return [dict(r._mapping) for r in result]


# ---- A. Success, private headers, and a cache hit that submits nothing ----------------------


async def test_http_generates_private_wav_then_serves_a_hit_without_a_submission(
    tts_env: Any,
) -> None:
    account, _ = tts_env["owner"]
    note = await _notification(tts_env["sessionmaker"], user=account)
    script = Script()
    app = _app(tts_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        first = await _post(client, _auth(tts_env, tts_env["owner"], "tts-first-0001"), note)
        assert first.status_code == 200
        assert first.headers["content-type"].startswith("audio/wav")
        assert first.headers["cache-control"] == "no-store"
        assert first.content[:4] == b"RIFF"
        assert len(script.requests) == 1

        second = await _post(client, _auth(tts_env, tts_env["owner"], "tts-second-02"), note)
        assert second.status_code == 200
        assert second.content == first.content
        assert len(script.requests) == 1  # the hit was served from private storage

    rows = await _tts_rows(tts_env["sessionmaker"])
    assert len(rows) == 1 and rows[0]["status"] == "active"
    # The wire request carries the approved contract and nothing else.
    (payload,) = script.requests
    assert payload["model"] == "bulbul:v3"
    assert payload["speaker"] == "shubh"
    assert payload["enable_cached_responses"] is False


async def test_http_stored_object_is_private_and_not_the_request_path(tts_env: Any) -> None:
    account, _ = tts_env["owner"]
    note = await _notification(tts_env["sessionmaker"], user=account)
    app = _app(tts_env, Script())
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(client, _auth(tts_env, tts_env["owner"], "tts-private-01"), note)
    assert response.status_code == 200
    (row,) = await _tts_rows(tts_env["sessionmaker"])
    key = row["storage_key"]
    assert key.startswith("final/") and len(key) == len("final/") + 64
    # Random key: the notification identity appears nowhere in the stored key or the index.
    assert str(note) not in key


# ---- B. Refusals over HTTP: the standard envelope, no provider call, no spend ----------------


async def test_http_missing_voice_consent_returns_403_and_submits_nothing(tts_env: Any) -> None:
    account, session_id = await _new_account(tts_env["sessionmaker"], tts_env["refs"], voice=False)
    note = await _notification(tts_env["sessionmaker"], user=account)
    script = Script()
    app = _app(tts_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(tts_env, (account, session_id), "tts-consent-01"), note
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "AI_CONSENT_REQUIRED"
    assert script.requests == []
    assert await _tts_rows(tts_env["sessionmaker"]) == []


async def test_http_another_users_notification_is_404_and_submits_nothing(tts_env: Any) -> None:
    owner, _ = tts_env["owner"]
    note = await _notification(tts_env["sessionmaker"], user=owner)
    script = Script()
    app = _app(tts_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(client, _auth(tts_env, tts_env["other"], "tts-foreign-1"), note)
    assert response.status_code == 404
    assert script.requests == []


async def test_http_disabled_feature_is_ai_unavailable_and_submits_nothing(tts_env: Any) -> None:
    account, _ = tts_env["owner"]
    note = await _notification(tts_env["sessionmaker"], user=account)
    script = Script()
    app = _app(tts_env, script, enabled=False)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(client, _auth(tts_env, tts_env["owner"], "tts-killed-01"), note)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert script.requests == []


async def test_http_provider_failure_falls_back_to_ai_unavailable_not_silence(tts_env: Any) -> None:
    account, _ = tts_env["owner"]
    note = await _notification(tts_env["sessionmaker"], user=account)
    script = Script(status=401)  # authentication failure: proven not sent, then exhausted
    app = _app(tts_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(client, _auth(tts_env, tts_env["owner"], "tts-fallback-1"), note)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert response.headers.get("content-type", "").startswith("application/json")
    assert response.content[:4] != b"RIFF"  # never a partial or fake audio body


async def test_http_rejects_unknown_fields_and_missing_identity(tts_env: Any) -> None:
    app = _app(tts_env, Script())
    async with app.router.lifespan_context(app), client_for(app) as client:
        extra = await client.post(
            PATH,
            headers=_auth(tts_env, tts_env["owner"], "tts-extra-001"),
            json={"notification_id": str(uuid.uuid4()), "text": "arbitrary text to speak"},
        )
        missing = await client.post(
            PATH, headers=_auth(tts_env, tts_env["owner"], "tts-missing-1"), json={}
        )
    assert extra.status_code == 422  # no arbitrary-text TTS proxy: the schema refuses it
    assert missing.status_code == 422


async def test_http_requires_authentication(tts_env: Any) -> None:
    app = _app(tts_env, Script())
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(PATH, json={"notification_id": str(uuid.uuid4())})
    assert response.status_code == 401


# ---- C. The quota counts cache hits too (60 per rolling hour) ------------------------------


async def test_http_quota_includes_cache_hits(tts_env: Any) -> None:
    """A cache hit spends the hourly TTS quota, and the refusal is the AI envelope with no submit.

    The platform's default per-minute limiter (60/min per account) sits in front of every
    authenticated route and would fire first in a burst. So the hourly AI quota is filled through
    the same real Redis counter the route charges, as the STT suite does, and one HTTP request then
    proves the refusal path end to end.
    """
    from app.modules.ai import quota

    account, _ = tts_env["owner"]
    note = await _notification(tts_env["sessionmaker"], user=account)
    script = Script()
    app = _app(tts_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        # Generate once so every following request is a cache hit.
        seeded = await _post(client, _auth(tts_env, tts_env["owner"], "tts-quota-seed"), note)
        assert seeded.status_code == 200
        assert len(script.requests) == 1

        # Spend the remaining hourly units through the real counter, as cache hits would.
        for index in range(quota.TTS_HOURLY.limit - 1):
            await quota.charge(
                tts_env["redis"],
                policy=quota.TTS_HOURLY,
                account=account,
                op=f"fill-{index}",
                now=NOW,
            )
        # The limit is reached: the next request, even a cache hit, is refused.
        blocked = await _post(client, _auth(tts_env, tts_env["owner"], "tts-quota-over"), note)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "AI_RATE_LIMITED"
    assert "retry-after" in {k.lower() for k in blocked.headers}
    assert len(script.requests) == 1  # the refused request submitted nothing
