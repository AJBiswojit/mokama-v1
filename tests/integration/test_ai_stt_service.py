"""Speech-to-text service over real PostgreSQL and real Redis (Prompt 19, Batch 19C-1).

The provider is the real ``SarvamSpeechProvider`` (Saaras v4 adapter, shared async transport) on an
injected httpx ``MockTransport``. Credentials are synthetic and no network leaves the process. The
database and Redis are real, and every assertion reads persisted state: balances, reservation and
attempt states, quota counters, lease keys and the wire count.

Synchronisation uses events, not sleeps: a handler signals that it reached the wire, and the test
acts only after that signal.
"""

# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from app.core.clock import FrozenClock
from app.core.errors import AppError, Conflict, ExternalCallInTransaction, ValidationFailed
from app.core.uow import UnitOfWork, in_transaction
from app.modules.ai import budget, consent, quota, repository
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.gate import AIGate
from app.modules.ai.pricing import (
    FEATURE_BUDGET_MICRO_INR,
    IST,
    Feature,
    sarvam_saaras_v4_stt_versions,
)
from app.modules.ai.quota import AIRateLimitedError
from app.modules.ai.sarvam.contract import STT_MAX_RESPONSE_BYTES, AppLocale
from app.modules.ai.sarvam.provider import SarvamSpeechProvider
from app.modules.ai.sarvam.transport import RetryPolicy, SarvamTransport
from app.modules.ai.speech import transcribe_speech
from sqlalchemy import text

from tests.integration.ai_consent_support import grant_ai, quota_redis  # noqa: F401
from tests.integration.jobs_support import make_employer, reference_data
from tests.unit.speech_fixtures import wav_bytes

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
PERIOD = "2026-12"
SECRET = b"synthetic-audio-secret-not-real-0000000000"
ENABLED = AIGate.from_settings(ai_enabled=True, ai_disabled_features="")
STT_BREAKER_KEY = "ai:circuit:sarvam:stt"
GLOBAL_LEASE_KEY = "ai:stt-lease:global"
ONE_SECOND_COST = 8_167  # ceil(490000 / 60)
# An UNKNOWN outcome keeps the whole reservation: two worst-case attempts of one second.
RESERVED_BOUND = 2 * ONE_SECOND_COST
THIRTY_SECOND_COST = 245_000
OK_TRANSCRIPT = "मुझे बेंगलुरु में दो मिस्त्री चाहिए"


def _ok(transcript: str = OK_TRANSCRIPT, language: str | None = "hi-IN") -> httpx.Response:
    import json

    payload: dict[str, Any] = {"request_id": "synthetic-1", "transcript": transcript}
    if language is not None:
        payload["language_code"] = language
    return httpx.Response(200, content=json.dumps(payload).encode())


class Script:
    """Per-wire-attempt behaviour, recording the wire count and transaction state at each send."""

    def __init__(self, *steps: Callable[[httpx.Request], Any]) -> None:
        self._steps = list(steps)
        self.requests: list[httpx.Request] = []
        self.transaction_open_at_send: list[bool] = []
        self.on_send: Callable[[], None] | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.transaction_open_at_send.append(in_transaction())
        if self.on_send is not None:
            self.on_send()
        index = min(len(self.requests), len(self._steps)) - 1
        result = self._steps[index](request)
        if inspect.isawaitable(result):
            response: httpx.Response = await result
            return response
        assert isinstance(result, httpx.Response)
        return result


def _connect_error(_r: httpx.Request) -> Any:
    raise httpx.ConnectError("synthetic name resolution failure")


def _read_timeout(_r: httpx.Request) -> Any:
    raise httpx.ReadTimeout("synthetic read timeout")


async def _no_sleep(_: float) -> None:
    return None


def _provider(script: Script, *, max_attempts: int = 2) -> SarvamSpeechProvider:
    transport = SarvamTransport(
        api_key="synthetic-key-not-real",
        transport=httpx.MockTransport(script),
        retry=RetryPolicy(max_attempts=max_attempts, backoff_seconds=0.0),
        sleep=_no_sleep,
    )
    return SarvamSpeechProvider(transport)


async def _seed_prices(sessionmaker: Any) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_saaras_v4_stt_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)


async def _account(sessionmaker: Any, *, voice: bool = True) -> uuid.UUID:
    refs = await reference_data(sessionmaker)
    account, _session = await make_employer(sessionmaker, now=NOW, refs=refs)
    await grant_ai(sessionmaker, account=account, now=NOW)
    if voice:
        await grant_ai(
            sessionmaker, account=account, purpose=consent.PURPOSE_VOICE_PROCESSING, now=NOW
        )
    return account


@pytest.fixture(autouse=True)
async def _fresh_state(quota_redis: Any) -> Any:
    await quota_redis.delete(STT_BREAKER_KEY, GLOBAL_LEASE_KEY)
    yield
    await quota_redis.delete(STT_BREAKER_KEY, GLOBAL_LEASE_KEY)


async def _run(
    sessionmaker: Any,
    redis: Any,
    provider: Any,
    *,
    account: uuid.UUID,
    key: str,
    audio: bytes | None = None,
    locale: AppLocale = AppLocale.HI,
    media_type: str = "audio/wav",
    **kw: Any,
) -> Any:
    return await transcribe_speech(
        sessionmaker,
        gate=kw.pop("gate", ENABLED),
        provider=provider,
        account=account,
        audio=wav_bytes(16_000) if audio is None else audio,
        media_type=media_type,
        locale=locale,
        key=key,
        now=kw.pop("now", NOW),
        audio_secret=SECRET,
        quota_client=redis,
        **kw,
    )


async def _state(sessionmaker: Any) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        reservations = (
            (await uow.session.execute(text("SELECT state FROM ai_reservations"))).scalars().all()
        )
        attempts = (
            (
                await uow.session.execute(
                    text("SELECT state FROM ai_attempts ORDER BY created_at, attempt_no")
                )
            )
            .scalars()
            .all()
        )
        counters = (
            await uow.session.execute(
                text(
                    "SELECT committed_micro_inr, reserved_micro_inr, unknown_micro_inr "
                    "FROM ai_budget_counters WHERE scope = 'stt' AND period_key = :p"
                ),
                {"p": PERIOD},
            )
        ).first()
    c = counters or (0, 0, 0)
    return {
        "reservations": list(reservations),
        "attempts": list(attempts),
        "committed": int(c[0]),
        "reserved": int(c[1]),
        "unknown": int(c[2]),
    }


async def _quota_used(redis: Any, account: uuid.UUID) -> tuple[int, int]:
    digest = quota._stt_digest(account)
    requests = await redis.get(f"ai:quota:stt_requests:{digest}:2026-12-29")
    seconds = await redis.get(f"ai:quota:stt_seconds:{digest}:2026-12-29")
    return int(requests or 0), int(seconds or 0)


async def _lease_held(redis: Any, account: uuid.UUID) -> bool:
    return bool(await redis.exists(f"ai:stt-lease:account:{quota._stt_digest(account)}"))


# ---- A. Successful Odia, Hindi and English transcription -----------------------------------


async def test_a_each_application_locale_maps_to_its_provider_language(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    expected = {AppLocale.OR: "od-IN", AppLocale.HI: "hi-IN", AppLocale.EN: "en-IN"}
    script = Script(
        lambda _r: _ok("ଦୁଇ ଜଣ ମିସ୍ତ୍ରୀ", "od-IN"),
        lambda _r: _ok("two masons", "en-IN"),
        lambda _r: _ok(OK_TRANSCRIPT, "hi-IN"),
    )
    provider = _provider(script)
    outcomes = []
    for index, locale in enumerate([AppLocale.OR, AppLocale.EN, AppLocale.HI]):
        outcomes.append(
            await _run(
                sessionmaker,
                quota_redis,
                provider,
                account=account,
                key=f"locale-{index}",
                locale=locale,
            )
        )
    sent = [
        request.content.split(b'name="language_code"\r\n\r\n')[1].split(b"\r\n")[0].decode()
        for request in script.requests
    ]
    assert sent == [expected[AppLocale.OR], expected[AppLocale.EN], expected[AppLocale.HI]]
    assert [o.status for o in outcomes] == ["transcript"] * 3
    assert outcomes[0].transcript == "ଦୁଇ ଜଣ ମିସ୍ତ୍ରୀ"
    assert all(o.locale in {"or", "en", "hi"} for o in outcomes)


async def test_a_successful_call_commits_exact_estimate_and_releases_the_lease(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="ok-0001"
    )
    assert outcome.status == "transcript"
    assert outcome.transcript == OK_TRANSCRIPT
    state = await _state(sessionmaker)
    assert state["reservations"] == ["committed"]
    assert state["attempts"] == ["succeeded"]
    assert state["committed"] == ONE_SECOND_COST
    assert state["reserved"] == 0 and state["unknown"] == 0
    assert await _quota_used(quota_redis, account) == (1, 1)
    assert not await _lease_held(quota_redis, account)
    assert len(script.requests) == 1


# ---- B. Authorization and consent refusal ----------------------------------------------------


async def test_b_missing_voice_consent_refuses_before_any_quota_reservation_or_wire(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker, voice=False)
    script = Script(lambda _r: _ok())
    with pytest.raises(AppError) as caught:
        await _run(sessionmaker, quota_redis, _provider(script), account=account, key="nov-0001")
    assert caught.value.code == "AI_CONSENT_REQUIRED"
    assert script.requests == []
    assert await _quota_used(quota_redis, account) == (0, 0)
    assert (await _state(sessionmaker))["reservations"] == []
    assert not await _lease_held(quota_redis, account)


async def test_b_disabled_feature_never_reaches_the_provider(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    off = AIGate.from_settings(ai_enabled=True, ai_disabled_features="stt")
    script = Script(lambda _r: _ok())
    with pytest.raises(AIUnavailableError) as caught:
        await _run(
            sessionmaker,
            quota_redis,
            _provider(script),
            account=account,
            key="off-0001",
            gate=off,
        )
    assert caught.value.details["reason"] == "feature_disabled"
    assert script.requests == []
    assert await _quota_used(quota_redis, account) == (0, 0)


async def test_o_missing_provider_or_quota_store_fails_closed_without_spend(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    with pytest.raises(AIUnavailableError) as no_provider:
        await _run(sessionmaker, quota_redis, None, account=account, key="cfg-0001")
    assert no_provider.value.details["reason"] == "provider_not_configured"
    with pytest.raises(AIUnavailableError) as no_store:
        await transcribe_speech(
            sessionmaker,
            gate=ENABLED,
            provider=_provider(Script(lambda _r: _ok())),
            account=account,
            audio=wav_bytes(16_000),
            media_type="audio/wav",
            locale=AppLocale.EN,
            key="cfg-0002",
            now=NOW,
            audio_secret=SECRET,
            quota_client=None,
        )
    assert no_store.value.details["reason"] == "quota_store_unavailable"
    assert (await _state(sessionmaker))["reservations"] == []


# ---- C. Unsupported and malformed audio ------------------------------------------------------


def _eight_bit_wav() -> bytes:
    import struct

    data = b"\x80" * 100
    fmt = struct.pack("<HHIIHH", 1, 1, 16_000, 16_000, 1, 8)
    body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt
    body += b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


@pytest.mark.parametrize(
    ("audio", "media"),
    [
        (b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 200, "audio/wav"),  # MP3 under a WAV name
        (wav_bytes(16_000), "audio/mpeg"),  # contradictory declared type
        (wav_bytes(16_000)[:-500], "audio/wav"),  # truncated
        (_eight_bit_wav(), "audio/wav"),  # unsupported bit depth
        (wav_bytes(16_000, channels=3), "audio/wav"),  # too many channels
        (wav_bytes(16_000, rate=96_000), "audio/wav"),  # above the 48 kHz ceiling
        (b"", "audio/wav"),  # empty
    ],
    ids=[
        "mp3_as_wav",
        "mime_mismatch",
        "truncated",
        "eight_bit",
        "three_channels",
        "rate",
        "empty",
    ],
)
async def test_c_unsupported_or_malformed_audio_is_refused_before_any_spend(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any, audio: bytes, media: str
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())
    with pytest.raises(ValidationFailed):
        await _run(
            sessionmaker,
            quota_redis,
            _provider(script),
            account=account,
            key=f"bad-{uuid.uuid4().hex[:8]}",
            audio=audio,
            media_type=media,
        )
    assert script.requests == []
    assert await _quota_used(quota_redis, account) == (0, 0)
    assert (await _state(sessionmaker))["reservations"] == []


# ---- D. Exact duration and size boundaries ---------------------------------------------------


async def test_d_thirty_seconds_exactly_is_accepted_and_charged_as_thirty(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())
    audio = wav_bytes(30 * 8_000, rate=8_000)
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="edge-30s", audio=audio
    )
    assert outcome.status == "transcript"
    assert (await _state(sessionmaker))["committed"] == THIRTY_SECOND_COST
    assert await _quota_used(quota_redis, account) == (1, 30)


async def test_d_one_frame_over_thirty_seconds_is_refused(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())
    with pytest.raises(ValidationFailed):
        await _run(
            sessionmaker,
            quota_redis,
            _provider(script),
            account=account,
            key="edge-31s",
            audio=wav_bytes(30 * 8_000 + 1, rate=8_000),
        )
    assert script.requests == []


async def test_d_maximum_stereo_48khz_clip_is_accepted_and_the_size_cap_is_respected(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    from app.modules.ai.sarvam.contract import STT_MAX_UPLOAD_BYTES

    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    audio = wav_bytes(30 * 48_000, rate=48_000, channels=2)
    assert len(audio) < STT_MAX_UPLOAD_BYTES  # 5.76 MB: duration, not size, is the binding limit
    script = Script(lambda _r: _ok())
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="max-48k", audio=audio
    )
    assert outcome.status == "transcript"
    too_big = wav_bytes(30 * 48_000, rate=48_000, channels=2) + b"\x00" * (STT_MAX_UPLOAD_BYTES)
    with pytest.raises(ValidationFailed):
        await _run(
            sessionmaker,
            quota_redis,
            _provider(Script(lambda _r: _ok())),
            account=account,
            key="max-over",
            audio=too_big,
        )


# ---- E. Account and global concurrency --------------------------------------------------------


async def test_e_second_concurrent_request_for_the_same_account_is_refused(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    release = asyncio.Event()
    sent = asyncio.Event()

    async def hold(_r: httpx.Request) -> httpx.Response:
        sent.set()
        await release.wait()
        return _ok()

    provider = _provider(Script(hold))
    first = asyncio.create_task(
        _run(sessionmaker, quota_redis, provider, account=account, key="conc-a")
    )
    await sent.wait()  # the first request is provably in flight at the wire
    with pytest.raises(AIRateLimitedError):
        await _run(sessionmaker, quota_redis, provider, account=account, key="conc-b")
    release.set()
    assert (await first).status == "transcript"
    assert not await _lease_held(quota_redis, account)


async def test_e_global_limit_refuses_a_seventeenth_account(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    holders = []
    for _ in range(quota.STT_GLOBAL_CONCURRENCY):
        holders.append(await quota.acquire_stt_lease(quota_redis, account=uuid.uuid4(), now=NOW))
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())
    with pytest.raises(AIRateLimitedError):
        await _run(sessionmaker, quota_redis, _provider(script), account=account, key="glob-1")
    assert script.requests == []
    assert await _quota_used(quota_redis, account) == (0, 0)
    for lease in holders:
        await quota.release_stt_lease(quota_redis, lease)


# ---- F. Daily request and duration exhaustion ------------------------------------------------


async def test_f_daily_request_limit_refuses_the_twenty_first_request(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    provider = _provider(Script(lambda _r: _ok()))
    for index in range(20):
        assert (
            await _run(sessionmaker, quota_redis, provider, account=account, key=f"day-{index:02}")
        ).status == "transcript"
    with pytest.raises(AIRateLimitedError):
        await _run(sessionmaker, quota_redis, provider, account=account, key="day-20")
    assert await _quota_used(quota_redis, account) == (20, 20)


async def test_f_daily_duration_limit_refuses_before_the_request_count_is_spent(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    provider = _provider(Script(lambda _r: _ok()))
    long_clip = wav_bytes(30 * 8_000, rate=8_000)
    for index in range(10):
        await _run(
            sessionmaker,
            quota_redis,
            provider,
            account=account,
            key=f"dur-{index:02}",
            audio=long_clip,
        )
    assert await _quota_used(quota_redis, account) == (10, 300)
    with pytest.raises(AIRateLimitedError):
        await _run(
            sessionmaker,
            quota_redis,
            provider,
            account=account,
            key="dur-10",
            audio=wav_bytes(8_000, rate=8_000),
        )
    assert await _quota_used(quota_redis, account) == (10, 300)  # no partial consumption


# ---- G. IST rollover -------------------------------------------------------------------------


async def test_g_limits_reset_at_the_ist_day_boundary(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    provider = _provider(Script(lambda _r: _ok(), lambda _r: _ok()))
    late = dt.datetime(2026, 12, 29, 23, 59, 50, tzinfo=IST)
    for index in range(20):
        await _run(
            sessionmaker, quota_redis, provider, account=account, key=f"roll-{index:02}", now=late
        )
    with pytest.raises(AIRateLimitedError):
        await _run(sessionmaker, quota_redis, provider, account=account, key="roll-x", now=late)
    early = dt.datetime(2026, 12, 30, 0, 0, 5, tzinfo=IST)
    outcome = await _run(
        sessionmaker, quota_redis, provider, account=account, key="roll-next", now=early
    )
    assert outcome.status == "transcript"


# ---- H. Consent withdrawal race --------------------------------------------------------------


async def test_h_consent_withdrawn_after_admission_stops_the_request_before_the_wire(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())

    async def withdraw() -> None:
        await consent.withdraw(
            sessionmaker,
            FrozenClock(NOW),
            account=account,
            purpose=consent.PURPOSE_VOICE_PROCESSING,
            ip_hash="0" * 64,
            agent="synthetic-test-agent",
        )

    with pytest.raises(AppError) as caught:
        await _run(
            sessionmaker,
            quota_redis,
            _provider(script),
            account=account,
            key="race-0001",
            after_admission=withdraw,
        )
    assert caught.value.code == "AI_CONSENT_REQUIRED"
    assert script.requests == []
    state = await _state(sessionmaker)
    assert state["reservations"] == ["released"]
    assert state["reserved"] == 0 and state["committed"] == 0
    assert await _quota_used(quota_redis, account) == (0, 0)  # refused before submission
    assert not await _lease_held(quota_redis, account)


# ---- I. Budget admission and settlement ------------------------------------------------------


async def test_i_budget_exhaustion_refuses_before_quota_is_spent(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        await repository.ensure_counters(uow.session, PERIOD, budget._limits(Feature.STT))
        await repository.adjust_counters(
            uow.session,
            PERIOD,
            ["stt"],
            committed=FEATURE_BUDGET_MICRO_INR[Feature.STT] - 1,
            now=NOW,
        )
    script = Script(lambda _r: _ok())
    with pytest.raises(AIUnavailableError) as caught:
        await _run(sessionmaker, quota_redis, _provider(script), account=account, key="bud-0001")
    assert caught.value.details["reason"] == "budget_exhausted"
    assert script.requests == []
    assert await _quota_used(quota_redis, account) == (0, 0)


async def test_i_settlement_never_drives_a_counter_negative(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    await _run(
        sessionmaker,
        quota_redis,
        _provider(Script(lambda _r: _ok())),
        account=account,
        key="neg-0001",
    )
    state = await _state(sessionmaker)
    assert state["committed"] >= 0 and state["reserved"] >= 0 and state["unknown"] >= 0


# ---- J/L. UNKNOWN preservation and provider retry classification ----------------------------


@pytest.mark.parametrize(
    "status",
    [401, 403, 402, 429, 500, 503],
    ids=["401", "403", "402", "429", "500", "503"],
)
async def test_j_received_error_status_is_unknown_and_never_retried(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any, status: int
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: httpx.Response(status, content=b"{}"))
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key=f"st-{status}"
    )
    assert outcome.status == "manual_fallback"
    assert outcome.reason == "unknown_outcome"
    assert len(script.requests) == 1  # never retried: a response means work may have run
    state = await _state(sessionmaker)
    assert state["reservations"] == ["unknown"]
    assert state["attempts"] == ["unknown"]
    assert state["unknown"] == RESERVED_BOUND and state["committed"] == 0


@pytest.mark.parametrize(
    ("body", "label"),
    [
        (b"not json at all", "invalid_json"),
        (b'{"transcript": "   ", "language_code": "hi-IN"}', "empty_transcript"),
        (b'{"transcript": "bad\\u0007control", "language_code": "hi-IN"}', "control_character"),
        (b'{"transcript": "x", "language_code": "xx-XX"}', "unknown_language"),
    ],
    ids=["invalid_json", "empty_transcript", "control_character", "unknown_language"],
)
async def test_j_malformed_successful_response_is_unknown_not_repaired(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any, body: bytes, label: str
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: httpx.Response(200, content=body))
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key=f"mal-{label}"
    )
    assert outcome.status == "manual_fallback"
    assert outcome.transcript is None
    assert len(script.requests) == 1
    assert (await _state(sessionmaker))["reservations"] == ["unknown"]


async def test_j_oversized_response_is_unknown_and_its_body_is_never_kept(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    big = b'{"transcript": "' + b"a" * (STT_MAX_RESPONSE_BYTES + 10) + b'"}'
    script = Script(lambda _r: httpx.Response(200, content=big))
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="oversize"
    )
    assert outcome.status == "manual_fallback"
    assert outcome.transcript is None
    assert len(script.requests) == 1
    assert (await _state(sessionmaker))["reservations"] == ["unknown"]


async def test_j_ambiguous_read_timeout_is_not_retried_and_stays_reserved(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(_read_timeout, lambda _r: _ok())
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="timeout-1"
    )
    assert outcome.reason == "unknown_outcome"
    assert len(script.requests) == 1  # the second scripted success is never reached
    state = await _state(sessionmaker)
    assert state["reservations"] == ["unknown"]
    assert state["unknown"] == RESERVED_BOUND


async def test_l_proven_pre_send_failure_is_retried_once_and_billed_once(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(_connect_error, lambda _r: _ok())
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="retry-ok"
    )
    assert outcome.status == "transcript"
    assert len(script.requests) == 2
    state = await _state(sessionmaker)
    assert state["attempts"] == ["failed_before_send", "succeeded"]
    assert state["committed"] == ONE_SECOND_COST  # one billed submission, not two
    assert state["reserved"] == 0
    assert await _quota_used(quota_redis, account) == (1, 1)


async def test_l_final_proven_pre_send_failure_releases_all_money(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(_connect_error, _connect_error)
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="retry-no"
    )
    assert outcome.status == "manual_fallback"
    assert outcome.reason == "not_sent"
    assert len(script.requests) == 2
    state = await _state(sessionmaker)
    assert state["attempts"] == ["failed_before_send", "failed_before_send"]
    assert state["committed"] == 0 and state["reserved"] == 0 and state["unknown"] == 0
    assert not await _lease_held(quota_redis, account)


async def test_l_cancellation_during_submission_keeps_the_exposure(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    sent = asyncio.Event()

    async def hang(_r: httpx.Request) -> httpx.Response:
        sent.set()
        await asyncio.Event().wait()  # never completes; cancelled by the test
        return _ok()

    task = asyncio.create_task(
        _run(sessionmaker, quota_redis, _provider(Script(hang)), account=account, key="cancel-1")
    )
    await sent.wait()  # the submission has begun on the wire
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = await _state(sessionmaker)
    assert state["reservations"] == ["unknown"]  # never released as though unsent
    assert state["unknown"] == RESERVED_BOUND


# ---- K. Duplicate request protection ---------------------------------------------------------


async def test_k_identical_replay_is_never_resubmitted(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())
    provider = _provider(script)
    first = await _run(sessionmaker, quota_redis, provider, account=account, key="dup-0001")
    second = await _run(sessionmaker, quota_redis, provider, account=account, key="dup-0001")
    assert first.status == "transcript"
    assert second.reason == "replay_not_resubmitted"
    assert second.transcript is None
    assert len(script.requests) == 1
    assert await _quota_used(quota_redis, account) == (1, 1)  # the replay charged nothing


async def test_k_same_key_with_different_audio_is_a_conflict(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    provider = _provider(Script(lambda _r: _ok()))
    await _run(sessionmaker, quota_redis, provider, account=account, key="clash-01")
    with pytest.raises(AppError) as caught:
        await _run(
            sessionmaker,
            quota_redis,
            provider,
            account=account,
            key="clash-01",
            audio=wav_bytes(9_000),
        )
    assert caught.value.http_status == 409


async def test_k_concurrent_identical_requests_reach_the_wire_once(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    release = asyncio.Event()
    sent = asyncio.Event()

    async def hold(_r: httpx.Request) -> httpx.Response:
        sent.set()
        await release.wait()
        return _ok()

    script = Script(hold)
    provider = _provider(script)
    first = asyncio.create_task(
        _run(sessionmaker, quota_redis, provider, account=account, key="same-key")
    )
    await sent.wait()
    with pytest.raises(AIRateLimitedError):  # the in-flight lease refuses the twin immediately
        await _run(sessionmaker, quota_redis, provider, account=account, key="same-key")
    release.set()
    assert (await first).status == "transcript"
    assert len(script.requests) == 1


# ---- Crash and accounting boundaries ---------------------------------------------------------


async def test_crash_after_durable_attempt_creation_never_reaches_the_wire(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())

    async def crash() -> None:
        raise RuntimeError("synthetic process crash after the attempt was recorded")

    with pytest.raises(RuntimeError):
        await _run(
            sessionmaker,
            quota_redis,
            _provider(script),
            account=account,
            key="crash-a",
            after_authorisation=crash,
        )
    assert script.requests == []
    state = await _state(sessionmaker)
    assert state["attempts"] == ["submitting"]  # durable record, no send
    assert not await _lease_held(quota_redis, account)  # the lease never outlives the process
    later = NOW + dt.timedelta(hours=1)
    async with UnitOfWork(sessionmaker) as uow:
        reservation_id, attempt_id = (
            await uow.session.execute(text("SELECT reservation_id, id FROM ai_attempts"))
        ).one()
    # A crashed process cannot prove the attempt never left, so the stale-pre-submission sweep
    # must refuse it; only the in-flight expiry may move it, and it moves to UNKNOWN.
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict):
            await budget.release_stale_pre_submission(
                uow.session,
                reservation_id=reservation_id,
                now=later,
                ttl=dt.timedelta(minutes=10),
            )
    async with UnitOfWork(sessionmaker) as uow:
        await budget.expire_inflight_attempt(
            uow.session,
            attempt_id=attempt_id,
            now=later,
            ttl=dt.timedelta(minutes=10),
        )
    final = await _state(sessionmaker)
    assert final["attempts"] == ["unknown"]
    assert final["reservations"] == ["unknown"]
    assert final["committed"] == 0
    assert final["unknown"] == RESERVED_BOUND


async def test_crash_after_provider_response_before_settlement_stays_unknown(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())

    async def broken_settlement(*_a: object, **_k: object) -> None:
        raise RuntimeError("synthetic database failure while settling")

    monkeypatch.setattr(budget, "record_success", broken_settlement)
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="settle-x"
    )
    assert outcome.status == "manual_fallback"
    assert outcome.reason == "accounting_failed"
    assert len(script.requests) == 1
    state = await _state(sessionmaker)
    assert state["reservations"] == ["unknown"]
    assert state["committed"] == 0 and state["unknown"] == RESERVED_BOUND


async def test_redis_unavailable_before_reservation_leaves_nothing_behind(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)

    class Down:
        def register_script(self, _script: str) -> Any:
            async def boom(**_kwargs: Any) -> Any:
                raise ConnectionError("synthetic outage")

            return boom

    script = Script(lambda _r: _ok())
    with pytest.raises(AIUnavailableError):
        await _run(sessionmaker, Down(), _provider(script), account=account, key="down-01")
    assert script.requests == []
    assert (await _state(sessionmaker))["reservations"] == []


# ---- Price and provenance --------------------------------------------------------------------


async def test_missing_speech_price_fails_closed_and_refunds_the_quota(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _account(sessionmaker)  # no STT price version seeded
    script = Script(lambda _r: _ok())
    with pytest.raises(AIUnavailableError) as caught:
        await _run(sessionmaker, quota_redis, _provider(script), account=account, key="noprice")
    assert caught.value.details["reason"] == "price_unavailable"
    assert script.requests == []
    assert await _quota_used(quota_redis, account) == (0, 0)
    assert (await _state(sessionmaker))["reservations"] == []


async def test_expired_speech_price_fails_closed(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    from app.modules.ai.pricing import PriceVersion

    expired = PriceVersion(
        version_id="expired",
        provider="sarvam",
        model="saaras:v4",
        feature=Feature.STT,
        billing_unit=sarvam_saaras_v4_stt_versions(verified_on=dt.date(2026, 12, 1))[
            0
        ].billing_unit,
        currency="INR",
        effective_from=dt.datetime(2026, 12, 1, tzinfo=IST),
        expires_at=dt.datetime(2026, 12, 20, tzinfo=IST),
        verified_on=dt.date(2026, 12, 1),
        source_url="https://docs.sarvam.ai/api/getting-started/pricing",
        rate_micro_inr=490_000,
    )
    async with UnitOfWork(sessionmaker) as uow:
        await repository.insert_price_version(uow.session, expired)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok())
    with pytest.raises(AIUnavailableError) as caught:
        await _run(sessionmaker, quota_redis, _provider(script), account=account, key="expired")
    assert caught.value.details["reason"] == "price_unavailable"
    assert script.requests == []


async def test_language_mismatch_returns_transcript_for_review_and_settles_spend(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok(language="en-IN"))  # employer chose Odia
    outcome = await _run(
        sessionmaker,
        quota_redis,
        _provider(script),
        account=account,
        key="lang-mis",
        locale=AppLocale.OR,
    )
    assert outcome.status == "transcript"
    assert outcome.transcript == OK_TRANSCRIPT  # valid text is preserved, never discarded
    assert outcome.requested_language == "od-IN"
    assert outcome.detected_language == "en-IN"
    assert outcome.review_required is True
    assert outcome.review_reason == "language_mismatch"
    assert len(script.requests) == 1  # never resubmitted because of the mismatch
    state = await _state(sessionmaker)
    assert state["reservations"] == ["committed"]  # the call was made, so it is billed


async def test_undetermined_language_is_valid_but_requires_review(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    # An explicit JSON null is the documented undetermined case, not a malformed response.
    script = Script(
        lambda _r: httpx.Response(
            200, json={"transcript": OK_TRANSCRIPT, "language_code": None, "request_id": "n-1"}
        )
    )
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="lang-null"
    )
    assert outcome.status == "transcript"
    assert outcome.detected_language is None
    assert outcome.review_required is True
    assert outcome.review_reason == "language_undetermined"
    assert "language_probability" not in outcome.model_dump()  # never fabricated


async def test_matching_language_needs_no_review(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(lambda _r: _ok(language="hi-IN"))
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="lang-hi"
    )
    assert outcome.status == "transcript"
    assert outcome.review_required is False
    assert outcome.review_reason is None


async def test_mixed_language_transcript_is_preserved_as_provided(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    # Synthetic mixed Hindi-English text. No native-speaker quality is claimed.
    mixed = "मुझे two masons बेंगलुरु में चाहिए"
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(
        lambda _r: httpx.Response(
            200,
            json={"transcript": mixed, "language_code": "hi-IN", "request_id": "r-mixed"},
        )
    )
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), account=account, key="lang-mixed"
    )
    assert outcome.status == "transcript"
    assert outcome.transcript == mixed
    assert outcome.review_required is False


# ---- Transport boundary and privacy ----------------------------------------------------------


async def test_m_no_transaction_is_open_at_the_wire(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    script = Script(_connect_error, lambda _r: _ok())
    await _run(sessionmaker, quota_redis, _provider(script), account=account, key="iso-01")
    assert script.transaction_open_at_send == [False, False]


async def test_m_a_provider_call_inside_an_open_transaction_is_refused_at_the_transport(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    script = Script(lambda _r: _ok())
    provider = _provider(script)
    async with UnitOfWork(sessionmaker):
        with pytest.raises(ExternalCallInTransaction):
            await provider.transcribe(
                audio=wav_bytes(16_000),
                media_type="audio/wav",
                locale=AppLocale.EN,
                timeout_seconds=5.0,
            )
    assert script.requests == []


async def test_n_no_raw_audio_or_transcript_is_persisted_in_any_accounting_row(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    import base64

    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    audio = wav_bytes(16_000)
    await _run(
        sessionmaker,
        quota_redis,
        _provider(Script(lambda _r: _ok())),
        account=account,
        key="priv-01",
        audio=audio,
    )
    async with UnitOfWork(sessionmaker) as uow:
        rows: list[str] = []
        for statement in (
            "SELECT CAST(t AS text) FROM ai_reservations t",
            "SELECT CAST(t AS text) FROM ai_attempts t",
            "SELECT CAST(t AS text) FROM ai_budget_counters t",
        ):
            rows.extend((await uow.session.execute(text(statement))).scalars())
    dump = "\n".join(rows)
    assert OK_TRANSCRIPT not in dump
    assert base64.b64encode(audio[:64]).decode() not in dump
    assert audio[44:64].hex() not in dump
    assert "priv-01" not in dump  # the raw client key is never stored; only a scoped digest is


async def test_no_cross_account_disclosure_of_a_transcript(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    alice = await _account(sessionmaker)
    bob = await _account(sessionmaker)
    alice_script = Script(lambda _r: _ok("alice private clip text"))
    bob_script = Script(lambda _r: _ok("bob own clip text"))
    alice_out = await _run(
        sessionmaker, quota_redis, _provider(alice_script), account=alice, key="shared-key"
    )
    bob_out = await _run(
        sessionmaker, quota_redis, _provider(bob_script), account=bob, key="shared-key"
    )
    assert alice_out.transcript == "alice private clip text"
    assert bob_out.transcript == "bob own clip text"  # bob never receives alice's replay
    assert len(bob_script.requests) == 1  # the same client key is independent per account
