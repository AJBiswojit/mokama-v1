"""Prompt 19 Batch 19C-1 sections 3, 4 and 5: authenticated POST /api/v1/ai/stt over real ASGI.

Real application routing and authentication, real PostgreSQL, real Redis, real multipart parsing,
the real Sarvam STT adapter, and httpx.MockTransport at the outbound HTTP boundary only. Every
credential and audio sample is synthetic. Nothing calls Sarvam.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid
from typing import Any

import httpx
import pytest
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.main import create_app
from app.modules.ai import consent, quota
from app.modules.ai.price_provisioning import provision_catalogue
from app.modules.ai.pricing import IST
from app.modules.reference.seed import run_seed
from sqlalchemy import text

from tests.integration.ai_consent_support import grant_ai, quota_redis  # noqa: F401
from tests.integration.jobs_support import add_auth_session, app_settings, client_for, headers
from tests.integration.requests_support import make_employer, reference_data
from tests.integration.test_ai_stt_quota import _wait_until_gone
from tests.integration.test_ai_stt_service import (
    GLOBAL_LEASE_KEY,
    NOW,
    ONE_SECOND_COST,
    RESERVED_BOUND,
    Script,
    _lease_held,
    _ok,
    _provider,
    _quota_used,
    _state,
)
from tests.unit.speech_fixtures import wav_bytes

pytestmark = pytest.mark.integration

# ruff: noqa: F811

PATH = "/api/v1/ai/stt"
DAY_BEFORE = NOW - dt.timedelta(days=1)
PROVIDER_LANGUAGE = {"or": "od-IN", "hi": "hi-IN", "en": "en-IN"}
SAMPLES = {
    "or": "ମୋତେ ବେଙ୍ଗାଲୁରୁରେ ଦୁଇ ଜଣ ମିସ୍ତ୍ରୀ ଦରକାର",
    "hi": "मुझे बेंगलुरु में दो मिस्त्री चाहिए",
    "en": "I need two masons in Bengaluru",
}
# Synthetic mixed-language transcript for review logic only. No quality claim.
MIXED = "मुझे two masons बेंगलुरु में चाहिए"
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


async def _provision(sessionmaker: Any) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        await provision_catalogue(
            uow.session,
            catalogue="sarvam-saaras-v4-stt-payg",
            verified_on=dt.date(2026, 12, 29),
            now=NOW,
            reason="Synthetic HTTP fixture provenance",
        )


async def _extend(sessionmaker: Any, *session_ids: uuid.UUID) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        for session_id in session_ids:
            from app.db.models.identity import AuthSession

            row = await uow.session.raw.get_one(AuthSession, session_id)
            row.expires_at = dt.datetime(2027, 1, 30, tzinfo=dt.UTC)


async def _new_account(
    sessionmaker: Any, refs: dict[str, uuid.UUID], *, ai: bool, voice: bool
) -> tuple[Any, Any]:
    account, session_id = await make_employer(sessionmaker, now=DAY_BEFORE, refs=refs)
    await _extend(sessionmaker, session_id)
    if ai:
        await grant_ai(sessionmaker, account=account, now=NOW)
    if voice:
        await grant_ai(
            sessionmaker, account=account, purpose=consent.PURPOSE_VOICE_PROCESSING, now=NOW
        )
    return account, session_id


@pytest.fixture
async def stt_env(
    test_settings: Settings, sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> Any:
    await quota_redis.delete(GLOBAL_LEASE_KEY, "ai:circuit:sarvam:stt")
    await run_seed(sessionmaker)
    await _provision(sessionmaker)
    refs = await reference_data(sessionmaker)
    account, session_id = await _new_account(sessionmaker, refs, ai=True, voice=True)
    settings = app_settings(test_settings)
    clock = FixedClock(NOW)
    yield {
        "settings": settings,
        "clock": clock,
        "sessionmaker": sessionmaker,
        "refs": refs,
        "redis": quota_redis,
        "account": (account, session_id),
    }
    await quota_redis.delete(GLOBAL_LEASE_KEY, "ai:circuit:sarvam:stt")


def _app(env: dict[str, Any], script: Script | None, *, enabled: bool = True, **extra: Any) -> Any:
    settings = env["settings"].model_copy(update={"ai_enabled": enabled, **extra})
    app = create_app(settings, clock=env["clock"])
    app.state.stt_provider = _provider(script or Script(lambda _r: _ok()))
    return app


def _auth(env: dict[str, Any], who: tuple[uuid.UUID, uuid.UUID], key: str | None) -> dict[str, str]:
    user_id, session_id = who
    out = headers(env["settings"], user_id, session_id, env["clock"])
    if key is not None:
        out["Idempotency-Key"] = f"synthetic-{key}"  # the API requires at least 8 characters
    return out


async def _post(
    client: httpx.AsyncClient,
    auth: dict[str, str],
    audio: bytes,
    *,
    language: str = "hi",
    media: str = "audio/wav",
) -> httpx.Response:
    return await client.post(
        PATH,
        headers=auth,
        files={"file": ("clip.wav", audio, media)},
        data={"language": language},
    )


# ---- A. Successful Odia, Hindi and English transcription over HTTP ---------------------------


@pytest.mark.parametrize("language", ["or", "hi", "en"])
async def test_http_transcribes_each_language_once_with_correct_wire_and_accounting(
    stt_env: Any, language: str
) -> None:
    audio = wav_bytes(16_000)  # one synthetic second
    script = Script(lambda _r: _ok(SAMPLES[language], PROVIDER_LANGUAGE[language]))
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client,
            _auth(stt_env, stt_env["account"], f"http-{language}"),
            audio,
            language=language,
        )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["status"] == "transcript" and body["transcript"] == SAMPLES[language]
    assert body["locale"] == language
    assert body["requested_language"] == PROVIDER_LANGUAGE[language]
    assert body["detected_language"] == PROVIDER_LANGUAGE[language]
    assert body["review_required"] is False and body["review_reason"] is None
    # Exactly one intended provider request, with the mapped language, model and mode.
    assert len(script.requests) == 1
    wire = script.requests[0]
    assert b"saaras:v4" in wire.content and b"transcribe" in wire.content
    assert PROVIDER_LANGUAGE[language].encode() in wire.content
    assert audio in wire.content  # the intended audio is forwarded
    # Durable accounting: one committed second, leases released, quota charged once.
    state = await _state(stt_env["sessionmaker"])
    assert state["reservations"] == ["committed"] and state["attempts"] == ["succeeded"]
    assert state["committed"] == ONE_SECOND_COST
    assert await _quota_used(stt_env["redis"], stt_env["account"][0]) == (1, 1)
    assert not await _lease_held(stt_env["redis"], stt_env["account"][0])
    assert not await stt_env["redis"].exists(GLOBAL_LEASE_KEY)


async def test_http_transcript_is_not_persisted_in_any_ai_or_audit_table(stt_env: Any) -> None:
    audio = wav_bytes(16_000)
    app = _app(stt_env, Script(lambda _r: _ok(SAMPLES["hi"], "hi-IN")))
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(client, _auth(stt_env, stt_env["account"], "priv-1"), audio)
    assert response.status_code == 200
    # Fixed statements only. Each scans one table's row text for the transcript.
    scans = (
        "SELECT count(*) FROM ai_price_versions WHERE ai_price_versions::text LIKE :n",
        "SELECT count(*) FROM ai_reservations WHERE ai_reservations::text LIKE :n",
        "SELECT count(*) FROM ai_attempts WHERE ai_attempts::text LIKE :n",
        "SELECT count(*) FROM ai_budget_counters WHERE ai_budget_counters::text LIKE :n",
        "SELECT count(*) FROM ai_evaluation_records WHERE ai_evaluation_records::text LIKE :n",
        "SELECT count(*) FROM audit_log WHERE audit_log::text LIKE :n",
        "SELECT count(*) FROM idempotency_keys WHERE idempotency_keys::text LIKE :n",
    )
    leaks = 0
    async with UnitOfWork(stt_env["sessionmaker"]) as uow:
        for statement in scans:
            leaks += int(
                await uow.session.scalar(text(statement), {"n": f"%{SAMPLES['hi']}%"}) or 0
            )
    assert leaks == 0


# ---- B. Authentication, feature admission and consent ----------------------------------------


async def test_http_missing_bearer_is_refused_before_any_work(stt_env: Any) -> None:
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(client, {"Idempotency-Key": "anon-1"}, wav_bytes(16_000))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"
    assert script.requests == []


async def test_http_disabled_feature_is_localized_and_reads_no_body(stt_env: Any) -> None:
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script, enabled=False)
    async with app.router.lifespan_context(app), client_for(app) as client:
        for language, expected in COPY.items():
            response = await client.post(
                PATH,
                headers={
                    **_auth(stt_env, stt_env["account"], f"off-{language}"),
                    "Accept-Language": language,
                },
                files={"file": ("clip.wav", wav_bytes(16_000), "audio/wav")},
                data={"language": "hi"},
            )
            assert response.status_code == 503
            error = response.json()["error"]
            assert error["code"] == "AI_UNAVAILABLE"
            assert error["message"] == expected
            assert "reason" not in json.dumps(error)  # internal reason never reaches the envelope
    assert script.requests == []
    state = await _state(stt_env["sessionmaker"])
    assert state["reservations"] == []


async def test_http_missing_ai_consent_is_refused_with_zero_wire_calls(stt_env: Any) -> None:
    account, session_id = await _new_account(
        stt_env["sessionmaker"], stt_env["refs"], ai=False, voice=False
    )
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, (account, session_id), "noai-1"), wav_bytes(16_000)
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "AI_CONSENT_REQUIRED"
    assert script.requests == []
    assert (await _state(stt_env["sessionmaker"]))["reservations"] == []


async def test_http_missing_voice_consent_is_refused_even_with_ai_consent(stt_env: Any) -> None:
    account, session_id = await _new_account(
        stt_env["sessionmaker"], stt_env["refs"], ai=True, voice=False
    )
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, (account, session_id), "novoice-1"), wav_bytes(16_000)
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "AI_CONSENT_REQUIRED"
    assert script.requests == []


async def test_http_worker_only_account_is_refused_without_quota_or_wire(stt_env: Any) -> None:
    from tests.integration.requests_support import make_worker

    # The employer role is checked in the database, not trusted from the token claim. A worker-only
    # account must be refused even with a valid session.
    worker, worker_session = await make_worker(
        stt_env["sessionmaker"], now=DAY_BEFORE, refs=stt_env["refs"]
    )
    await _extend(stt_env["sessionmaker"], worker_session)
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, (worker, worker_session), "worker-1"), wav_bytes(16_000)
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert script.requests == []
    assert await _quota_used(stt_env["redis"], worker) == (0, 0)


# ---- C. Multipart, WAV and size boundaries ---------------------------------------------------


async def test_http_invalid_multipart_is_refused_before_admission(stt_env: Any) -> None:
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.post(
            PATH,
            headers={**_auth(stt_env, stt_env["account"], "mp-1"), "Content-Type": "text/plain"},
            content=b"not a multipart body",
        )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    assert script.requests == []
    assert (await _state(stt_env["sessionmaker"]))["reservations"] == []


@pytest.mark.parametrize(
    ("audio", "media", "case"),
    [
        (b"ID3 synthetic mp3 bytes", "audio/mpeg", "unsupported_media"),
        (b"RIFF\x00\x00\x00\x00WAVEnot-a-real-chunk", "audio/wav", "malformed_wav"),
        (wav_bytes(16_000 * 31), "audio/wav", "over_30_seconds"),
    ],
)
async def test_http_unsupported_or_malformed_audio_is_refused_with_no_spend(
    stt_env: Any, audio: bytes, media: str, case: str
) -> None:
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, stt_env["account"], f"aud-{case}"), audio, media=media
        )
    assert response.status_code == 422, (case, response.text)
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    assert script.requests == []
    assert await _quota_used(stt_env["redis"], stt_env["account"][0]) == (0, 0)
    assert (await _state(stt_env["sessionmaker"]))["reservations"] == []


async def test_http_oversized_upload_is_refused_without_provider_contact(stt_env: Any) -> None:
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    too_big = wav_bytes(16_000) + b"\x00" * (7 * 1024 * 1024)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(client, _auth(stt_env, stt_env["account"], "big-1"), too_big)
    assert response.status_code in {413, 422}
    assert response.json()["error"]["code"] in {"VALIDATION_FAILED", "PAYLOAD_TOO_LARGE"}
    assert script.requests == []


# ---- D. Price, budget, transport outcomes -----------------------------------------------------


async def test_http_missing_price_is_refused_with_zero_wire_calls(stt_env: Any) -> None:
    # TRUNCATE is the owner-side way to reach the no-price state. Row DELETE is trigger-refused.
    async with UnitOfWork(stt_env["sessionmaker"]) as uow:
        await uow.session.execute(text("TRUNCATE ai_price_versions CASCADE"))
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, stt_env["account"], "noprice"), wav_bytes(16_000)
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert script.requests == []


async def test_http_budget_exhaustion_refuses_with_zero_wire_calls(stt_env: Any) -> None:
    from app.modules.ai import repository
    from app.modules.ai.pricing import (
        FEATURE_BUDGET_MICRO_INR,
        MONTHLY_BUDGET_MICRO_INR,
        Feature,
    )

    # Counters are created on first reservation. Create the STT and global rows, then exhaust them.
    async with UnitOfWork(stt_env["sessionmaker"]) as uow:
        await repository.ensure_counters(
            uow.session,
            "2026-12",
            {"stt": FEATURE_BUDGET_MICRO_INR[Feature.STT], "global": MONTHLY_BUDGET_MICRO_INR},
        )
        await uow.session.execute(
            text(
                "UPDATE ai_budget_counters SET committed_micro_inr = :limit "
                "WHERE scope = 'stt' AND period_key = '2026-12'"
            ),
            {"limit": FEATURE_BUDGET_MICRO_INR[Feature.STT]},
        )
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, stt_env["account"], "budget-1"), wav_bytes(16_000)
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert script.requests == []
    assert (await _state(stt_env["sessionmaker"]))["reserved"] == 0


async def test_http_provider_unavailable_is_unknown_and_never_retried(stt_env: Any) -> None:
    script = Script(lambda _r: httpx.Response(503, content=b'{"error":"busy"}'))
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, stt_env["account"], "down-1"), wav_bytes(16_000)
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert "busy" not in response.text  # provider error body is never disclosed
    assert len(script.requests) == 1  # never retried after a received response
    state = await _state(stt_env["sessionmaker"])
    assert state["reservations"] == ["unknown"] and state["unknown"] == RESERVED_BOUND


async def test_http_ambiguous_read_timeout_keeps_exposure_and_is_not_retried(stt_env: Any) -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic read timeout", request=request)

    script = Script(timeout)
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, stt_env["account"], "amb-1"), wav_bytes(16_000)
        )
    assert response.status_code == 503
    assert len(script.requests) == 1
    state = await _state(stt_env["sessionmaker"])
    assert state["reservations"] == ["unknown"] and state["unknown"] == RESERVED_BOUND
    assert not await _lease_held(stt_env["redis"], stt_env["account"][0])


async def test_http_invalid_provider_json_is_unknown_and_discloses_nothing(stt_env: Any) -> None:
    script = Script(lambda _r: httpx.Response(200, content=b"<html>not json</html>"))
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, stt_env["account"], "badjson"), wav_bytes(16_000)
        )
    assert response.status_code == 503
    assert "<html>" not in response.text
    assert len(script.requests) == 1
    assert (await _state(stt_env["sessionmaker"]))["unknown"] == RESERVED_BOUND


async def test_http_language_mismatch_returns_transcript_for_review_only(stt_env: Any) -> None:
    script = Script(lambda _r: _ok(MIXED, "en-IN"))
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, stt_env["account"], "mix-1"), wav_bytes(16_000), language="or"
        )
    assert response.status_code == 200
    body = response.json()
    assert body["transcript"] == MIXED
    assert body["review_required"] is True and body["review_reason"] == "language_mismatch"
    assert body["requested_language"] == "od-IN" and body["detected_language"] == "en-IN"
    assert len(script.requests) == 1  # never resubmitted because of the mismatch
    assert (await _state(stt_env["sessionmaker"]))["committed"] == ONE_SECOND_COST


# ---- E. Idempotency, replay and key scope ----------------------------------------------------


async def test_http_identical_replay_is_never_resubmitted(stt_env: Any) -> None:
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    audio = wav_bytes(16_000)
    async with app.router.lifespan_context(app), client_for(app) as client:
        first = await _post(client, _auth(stt_env, stt_env["account"], "replay-1"), audio)
        second = await _post(client, _auth(stt_env, stt_env["account"], "replay-1"), audio)
    assert first.status_code == 200
    assert second.status_code == 503  # no transcript is retained or re-served
    assert second.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert len(script.requests) == 1
    assert await _quota_used(stt_env["redis"], stt_env["account"][0]) == (1, 1)


async def test_http_same_key_with_different_audio_is_a_conflict(stt_env: Any) -> None:
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        await _post(client, _auth(stt_env, stt_env["account"], "clash-h"), wav_bytes(16_000))
        clash = await _post(client, _auth(stt_env, stt_env["account"], "clash-h"), wav_bytes(9_000))
    assert clash.status_code == 409
    assert len(script.requests) == 1


async def test_http_same_key_across_different_accounts_is_independent(stt_env: Any) -> None:
    other, other_session = await _new_account(
        stt_env["sessionmaker"], stt_env["refs"], ai=True, voice=True
    )
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        first = await _post(
            client, _auth(stt_env, stt_env["account"], "shared-key"), wav_bytes(16_000)
        )
        second = await _post(
            client, _auth(stt_env, (other, other_session), "shared-key"), wav_bytes(16_000)
        )
    assert first.status_code == 200 and second.status_code == 200
    assert len(script.requests) == 2
    assert await _quota_used(stt_env["redis"], stt_env["account"][0]) == (1, 1)
    assert await _quota_used(stt_env["redis"], other) == (1, 1)


# ---- F. Account isolation, sessions and quota ------------------------------------------------


async def test_http_same_account_two_sessions_share_one_quota(stt_env: Any) -> None:
    user_id, first_session = stt_env["account"]
    second_session = uuid.uuid4()
    await add_auth_session(stt_env["sessionmaker"], user_id, second_session, NOW)
    app = _app(stt_env, Script(lambda _r: _ok()))
    async with app.router.lifespan_context(app), client_for(app) as client:
        a = await _post(
            client, _auth(stt_env, (user_id, first_session), "sess-a"), wav_bytes(16_000)
        )
        b = await _post(
            client, _auth(stt_env, (user_id, second_session), "sess-b"), wav_bytes(16_000)
        )
    assert a.status_code == 200 and b.status_code == 200
    assert await _quota_used(stt_env["redis"], user_id) == (2, 2)


async def test_http_quota_is_not_reset_by_a_new_session_or_refresh(stt_env: Any) -> None:
    user_id, _first = stt_env["account"]
    await quota.charge_stt(
        stt_env["redis"], account=user_id, op="seed", now=NOW, seconds=1
    )  # one prior charge in this IST day
    fresh = uuid.uuid4()
    await add_auth_session(stt_env["sessionmaker"], user_id, fresh, NOW)
    app = _app(stt_env, Script(lambda _r: _ok()))
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, (user_id, fresh), "refresh-1"), wav_bytes(16_000)
        )
    assert response.status_code == 200
    assert await _quota_used(stt_env["redis"], user_id) == (2, 2)


async def test_http_different_accounts_sharing_an_ip_are_independent(stt_env: Any) -> None:
    other, other_session = await _new_account(
        stt_env["sessionmaker"], stt_env["refs"], ai=True, voice=True
    )
    app = _app(stt_env, Script(lambda _r: _ok()))
    shared_peer = ("198.19.9.9", 101)  # one client address for both accounts
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=shared_peer)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            a = await _post(client, _auth(stt_env, stt_env["account"], "ip-a"), wav_bytes(16_000))
            b = await _post(
                client, _auth(stt_env, (other, other_session), "ip-b"), wav_bytes(16_000)
            )
    assert a.status_code == 200 and b.status_code == 200


async def test_http_account_daily_request_limit_is_enforced_before_any_wire(stt_env: Any) -> None:
    user_id, _s = stt_env["account"]
    for index in range(quota.STT_DAILY_REQUESTS.limit):
        await quota.charge_stt(
            stt_env["redis"], account=user_id, op=f"fill-{index}", now=NOW, seconds=1
        )
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, stt_env["account"], "over-day"), wav_bytes(16_000)
        )
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "AI_RATE_LIMITED"
    assert "retry-after" in {k.lower() for k in response.headers}
    assert script.requests == []


async def test_http_ist_rollover_restores_the_daily_quota(stt_env: Any) -> None:
    user_id, _s = stt_env["account"]
    late = dt.datetime(2026, 12, 29, 23, 59, 30, tzinfo=IST)
    for index in range(quota.STT_DAILY_REQUESTS.limit):
        await quota.charge_stt(
            stt_env["redis"], account=user_id, op=f"late-{index}", now=late, seconds=1
        )
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    stt_env["clock"].at = dt.datetime(2026, 12, 30, 0, 0, 30, tzinfo=IST)  # next IST day
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await _post(
            client, _auth(stt_env, stt_env["account"], "rollover"), wav_bytes(16_000)
        )
    assert response.status_code == 200, response.text
    assert len(script.requests) == 1


async def test_http_account_concurrency_refuses_a_second_active_request(stt_env: Any) -> None:
    sent = asyncio.Event()
    release = asyncio.Event()

    async def hold(_r: httpx.Request) -> httpx.Response:
        sent.set()
        await release.wait()
        return _ok()

    script = Script(hold)
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        first = asyncio.create_task(
            _post(client, _auth(stt_env, stt_env["account"], "active-1"), wav_bytes(16_000))
        )
        await sent.wait()  # the first request is in flight on the wire
        second = await _post(
            client, _auth(stt_env, stt_env["account"], "active-2"), wav_bytes(16_000)
        )
        release.set()
        done = await first
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "AI_RATE_LIMITED"
    assert done.status_code == 200
    assert len(script.requests) == 1
    assert not await _lease_held(stt_env["redis"], stt_env["account"][0])


async def test_http_global_concurrency_refuses_when_sixteen_are_active(stt_env: Any) -> None:
    leases = []
    for _ in range(16):
        leases.append(
            await quota.acquire_stt_lease(stt_env["redis"], account=uuid.uuid4(), now=NOW)
        )
    script = Script(lambda _r: _ok())
    app = _app(stt_env, script)
    try:
        async with app.router.lifespan_context(app), client_for(app) as client:
            response = await _post(
                client, _auth(stt_env, stt_env["account"], "global-1"), wav_bytes(16_000)
            )
        assert response.status_code == 429
        assert script.requests == []
        assert await _quota_used(stt_env["redis"], stt_env["account"][0]) == (0, 0)
    finally:
        for lease in leases:
            await quota.release_stt_lease(stt_env["redis"], lease)


async def test_http_redis_unavailable_fails_closed_with_zero_wire_calls(stt_env: Any) -> None:
    broken = stt_env["settings"].model_copy(
        update={"redis_url": "redis://127.0.0.1:1/0", "redis_connect_timeout_seconds": 0.5}
    )
    script = Script(lambda _r: _ok())
    app = create_app(
        stt_env["settings"].model_copy(update={"ai_enabled": True}), clock=stt_env["clock"]
    )
    app.state.stt_provider = _provider(script)
    async with app.router.lifespan_context(app):
        from app.core.redis import create_redis

        app.state.redis = create_redis(broken)
        async with client_for(app) as client:
            response = await _post(
                client, _auth(stt_env, stt_env["account"], "redis-down"), wav_bytes(16_000)
            )
        await app.state.redis.aclose()
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert script.requests == []


# ---- Stale lease ownership over HTTP (Prompt 19 Batch 19C-1 closure §5) ---------------------
#
# Request A holds the account lease and is held inside its first provider attempt. Redis's own TTL
# then expires A's lease (PEXPIRE, observed with bounded polling). Request B acquires a valid
# replacement lease and is held inside its provider call. Each step is synchronised on an event, so
# nothing depends on a sleep duration. The provider double is bounded by ``asyncio.wait_for`` so a
# regression fails with an assertion rather than hanging.

_BOUND = 10.0
_B_MARK = b"\x5a\xa5\x5a\xa5\x5a\xa5\x5a\xa5"


def _marked_wav() -> bytes:
    """One synthetic second whose first samples carry a marker, so B's request is identifiable."""
    audio = bytearray(wav_bytes(16_000))
    audio[44:52] = _B_MARK  # the RIFF header and fmt/data chunk headers occupy the first 44 bytes
    return bytes(audio)


async def _expire_account_lease(redis: Any, account: uuid.UUID) -> bytes:
    key = f"ai:stt-lease:account:{quota._stt_digest(account)}"
    owner: bytes | None = await redis.get(key)
    assert owner is not None, "the lease must be held before it is expired"
    await redis.pexpire(key, 1)
    await _wait_until_gone(redis, key)
    return owner


async def _account_owner(redis: Any, account: uuid.UUID) -> bytes | None:
    value: bytes | None = await redis.get(f"ai:stt-lease:account:{quota._stt_digest(account)}")
    return value


async def test_http_superseded_owner_cannot_start_a_retry_or_release_the_newer_lease(
    stt_env: Any,
) -> None:
    redis = stt_env["redis"]
    account = stt_env["account"][0]
    a_sent, hold_a = asyncio.Event(), asyncio.Event()
    b_sent, hold_b = asyncio.Event(), asyncio.Event()
    calls = 0
    stale_retries: list[httpx.Request] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if _B_MARK in request.content:
            # B: identified by its audio content, not by arrival order.
            b_sent.set()
            await asyncio.wait_for(hold_b.wait(), _BOUND)
            return _ok()
        if calls == 1:
            # A: the first wire attempt is refused before any bytes are sent (proven NOT_SENT),
            # so the transport would retry. The retry must not start under superseded ownership.
            a_sent.set()
            await asyncio.wait_for(hold_a.wait(), _BOUND)
            raise httpx.ConnectError("synthetic refused before send", request=request)
        stale_retries.append(request)  # A's retry: recorded, and must never exist
        return _ok()

    script = Script(provider)
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        a_task = asyncio.create_task(
            _post(client, _auth(stt_env, stt_env["account"], "lease-a"), wav_bytes(16_000))
        )
        await asyncio.wait_for(a_sent.wait(), _BOUND)
        await _expire_account_lease(redis, account)

        b_task = asyncio.create_task(
            _post(client, _auth(stt_env, stt_env["account"], "lease-b"), _marked_wav())
        )
        await asyncio.wait_for(b_sent.wait(), _BOUND)
        b_owner = await _account_owner(redis, account)
        assert b_owner is not None

        # The valid owner's lease is respected: a third request is refused before any charge.
        refused = await _post(
            client, _auth(stt_env, stt_env["account"], "lease-c"), wav_bytes(16_000)
        )
        assert refused.status_code == 429
        assert refused.json()["error"]["code"] == "AI_RATE_LIMITED"

        hold_a.set()
        a_response = await asyncio.wait_for(a_task, _BOUND)
        # A's lease cleanup did not release B's lease: the owner token is unchanged.
        assert await _account_owner(redis, account) == b_owner

        hold_b.set()
        b_response = await asyncio.wait_for(b_task, _BOUND)

    # A never started a second wire attempt under superseded ownership.
    assert stale_retries == []
    assert calls == 2
    assert a_response.status_code == 503
    assert a_response.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert b_response.status_code == 200 and b_response.json()["status"] == "transcript"
    state = await _state(stt_env["sessionmaker"])
    assert sorted(state["reservations"]) == ["committed", "released"]
    assert state["committed"] == ONE_SECOND_COST
    assert state["unknown"] == 0
    # Quota: A's authorised first submission and B are each charged once; the refused request
    # never reached the charge.
    assert await _quota_used(redis, account) == (2, 2)
    assert not await _lease_held(redis, account)
    assert not await redis.exists(GLOBAL_LEASE_KEY)


async def test_http_submitted_attempt_of_superseded_owner_keeps_unknown_exposure(
    stt_env: Any,
) -> None:
    redis = stt_env["redis"]
    account = stt_env["account"][0]
    a_sent, hold_a = asyncio.Event(), asyncio.Event()
    b_sent, hold_b = asyncio.Event(), asyncio.Event()
    calls = 0

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            # A's attempt has reached the wire. An ambiguous read timeout keeps its exposure.
            a_sent.set()
            await asyncio.wait_for(hold_a.wait(), _BOUND)
            raise httpx.ReadTimeout("synthetic read timeout", request=request)
        b_sent.set()
        await asyncio.wait_for(hold_b.wait(), _BOUND)
        return _ok()

    script = Script(provider)
    app = _app(stt_env, script)
    async with app.router.lifespan_context(app), client_for(app) as client:
        a_task = asyncio.create_task(
            _post(client, _auth(stt_env, stt_env["account"], "submitted-a"), wav_bytes(16_000))
        )
        await asyncio.wait_for(a_sent.wait(), _BOUND)
        await _expire_account_lease(redis, account)

        b_task = asyncio.create_task(
            _post(client, _auth(stt_env, stt_env["account"], "submitted-b"), wav_bytes(16_000))
        )
        await asyncio.wait_for(b_sent.wait(), _BOUND)
        b_owner = await _account_owner(redis, account)
        assert b_owner is not None

        hold_a.set()
        a_response = await asyncio.wait_for(a_task, _BOUND)
        # The stale owner's cleanup left the newer owner's lease in place.
        assert await _account_owner(redis, account) == b_owner
        assert await _lease_held(redis, account)

        hold_b.set()
        b_response = await asyncio.wait_for(b_task, _BOUND)

    assert calls == 2  # one submission for A, one for B; no duplicate for either
    assert a_response.status_code == 503
    assert b_response.status_code == 200
    state = await _state(stt_env["sessionmaker"])
    # A's exposure is kept as UNKNOWN for recovery, never released; B settled once.
    assert sorted(state["reservations"]) == ["committed", "unknown"]
    assert state["unknown"] == RESERVED_BOUND
    assert state["committed"] == ONE_SECOND_COST
    assert await _quota_used(redis, account) == (2, 2)
    assert not await _lease_held(redis, account)
    assert not await redis.exists(GLOBAL_LEASE_KEY)


# ---- helpers ---------------------------------------------------------------------------------
