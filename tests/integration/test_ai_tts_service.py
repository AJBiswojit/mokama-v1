"""Private text-to-speech service over real PostgreSQL, Redis and local storage (Prompt 19, 19C-2).

Every assertion reads persisted state: index rows, object presence in storage, reservation and
attempt states, accounting counters, quota keys and the provider call count. Refusals are checked
to make no provider call. Expiry boundaries are exercised with an injected clock, not sleeps.
"""

# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.errors import AppError, NotFound
from app.core.uow import UnitOfWork
from app.db.models.trust_ops import Notification
from app.modules.ai import consent, tts, tts_cache, tts_sources
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.gate import AIGate
from app.modules.ai.price_provisioning import provision_catalogue
from app.modules.ai.pricing import IST
from app.modules.ai.sarvam.failures import FailureKind, ProviderFailureError
from app.modules.ai.sarvam.tts import TtsResult
from app.modules.users.storage import LocalStorage
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.integration.ai_consent_support import grant_ai, quota_redis  # noqa: F401
from tests.integration.requests_support import make_employer, reference_data
from tests.unit.speech_fixtures import wav_bytes

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
SECRET = b"synthetic-tts-cache-secret-not-real-0000000000"
ENABLED = AIGate.from_settings(ai_enabled=True, ai_disabled_features="")
TTS_BREAKER_KEY = "ai:circuit:sarvam:tts"
GLOBAL_LEASE_KEY = "ai:stt-lease:global"
THIRTY_DAYS = dt.timedelta(days=30)
TEXT_HI = "Request accepted. Your booking is confirmed."


class FakeTts:
    """Records every provider call. Behaviour is injected per test; no network is used."""

    max_attempts = 2

    def __init__(self, *, error: BaseException | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error

    async def synthesize(
        self,
        *,
        text: str,
        locale: Any,
        speaker: str,
        timeout_seconds: float,
        before_attempt: Any = None,
    ) -> TtsResult:
        self.calls.append({"text": text, "locale": locale.value, "speaker": speaker})
        if self.error is not None:
            raise self.error
        return TtsResult(wav=wav_bytes(8_000), request_id="synthetic", characters=len(text))


class FailingStorage:
    """Storage whose write or delete fails. Reads and other operations delegate to real storage."""

    def __init__(self, inner: LocalStorage, *, fail_put: bool = False, fail_delete: bool = False):
        self.inner = inner
        self.fail_put = fail_put
        self.fail_delete = fail_delete

    async def put_final(self, key: str, content: bytes) -> str | None:
        if self.fail_put:
            raise OSError("synthetic write failure")
        return await self.inner.put_final(key, content)

    async def read(self, key: str, limit: int, version: str | None = None) -> bytes:
        return await self.inner.read(key, limit, version)

    async def delete_final(self, key: str) -> None:
        if self.fail_delete:
            raise OSError("synthetic delete failure")
        await self.inner.delete_final(key)


async def _seed_price(sessionmaker: Any) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        await provision_catalogue(
            uow.session,
            catalogue="sarvam-bulbul-v3-tts-payg",
            verified_on=dt.date(2026, 12, 29),
            now=NOW,
            reason="Synthetic test fixture provenance",
        )


async def _notification(
    sessionmaker: Any,
    *,
    user: uuid.UUID,
    language: str = "hi",
    title: str = "Request accepted",
    body: str = "Your booking is confirmed.",
) -> uuid.UUID:
    row_id = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            Notification(
                id=row_id,
                user_id=user,
                notification_type="request_accepted",
                title_code="notification.request_accepted.title",
                body_code="notification.request_accepted.body",
                params={},
                dedupe_key=f"tts-test:{row_id}",
                language=language,
                template_version=1,
                rendered_title=title,
                rendered_body=body,
                stream_seq=uuid.uuid4().int % 2_000_000_000 + 1,
                created_at=NOW,
            )
        )
        await uow.session.flush()
    return row_id


async def _account(
    sessionmaker: Any, refs: dict[str, uuid.UUID], *, voice: bool = True
) -> uuid.UUID:
    account, _session = await make_employer(sessionmaker, now=NOW, refs=refs)
    await grant_ai(sessionmaker, account=account, now=NOW)
    if voice:
        await grant_ai(
            sessionmaker, account=account, purpose=consent.PURPOSE_VOICE_PROCESSING, now=NOW
        )
    return account


@pytest.fixture
async def env(
    request: Any, sessionmaker: Any, truncate_tables: None, quota_redis: Any, tmp_path: Any
) -> Any:
    await quota_redis.delete(TTS_BREAKER_KEY, GLOBAL_LEASE_KEY)
    refs = await reference_data(sessionmaker)
    if request.node.get_closest_marker("no_price") is None:
        await _seed_price(sessionmaker)
    owner = await _account(sessionmaker, refs)
    other = await _account(sessionmaker, refs)
    storage = LocalStorage(SECRET.decode(), tmp_path / "private")
    yield {
        "sessionmaker": sessionmaker,
        "redis": quota_redis,
        "storage": storage,
        "owner": owner,
        "other": other,
        "refs": refs,
    }
    await quota_redis.delete(TTS_BREAKER_KEY, GLOBAL_LEASE_KEY)


async def _speak(
    env: dict[str, Any],
    *,
    notification: uuid.UUID,
    key: str,
    account: uuid.UUID | None = None,
    provider: Any = None,
    storage: Any = None,
    now: dt.datetime = NOW,
    gate: AIGate = ENABLED,
) -> tts.TtsOutcome:
    return await tts.synthesize_notification(
        env["sessionmaker"],
        gate=gate,
        provider=provider if provider is not None else env.setdefault("provider", FakeTts()),
        storage=storage if storage is not None else env["storage"],
        account=account if account is not None else env["owner"],
        notification_id=notification,
        key=key,
        now=now,
        cache_secret=SECRET,
        production=False,
        quota_client=env["redis"],
        clock=lambda: now,
    )


async def _rows(sessionmaker: Any) -> list[dict[str, Any]]:
    async with UnitOfWork(sessionmaker) as uow:
        result = await uow.session.execute(
            text(
                "SELECT id, status, expires_at, created_at, invalidation_reason, deletion_state, "
                "storage_key, byte_size, deletion_attempts, next_attempt_at "
                "FROM ai_tts_audio ORDER BY created_at"
            )
        )
        return [dict(r._mapping) for r in result]


async def _counters(sessionmaker: Any) -> dict[str, int]:
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.execute(
                text(
                    "SELECT COALESCE(SUM(committed_micro_inr),0) AS c, "
                    "COALESCE(SUM(reserved_micro_inr),0) AS r, "
                    "COALESCE(SUM(unknown_micro_inr),0) AS u "
                    "FROM ai_budget_counters WHERE scope = 'tts'"
                )
            )
        ).first()
        reservations = (
            (await uow.session.execute(text("SELECT state FROM ai_reservations"))).scalars().all()
        )
    assert row is not None
    return {
        "committed": int(row[0]),
        "reserved": int(row[1]),
        "unknown": int(row[2]),
        "reservations": len(reservations),
    }


# ---- A. Generation, then a private cache hit that submits nothing ----------------------------


async def test_generates_once_then_serves_the_cache_without_a_second_submission(env: Any) -> None:
    note = await _notification(
        env["sessionmaker"], user=env["owner"], title="Request accepted", body=TEXT_HI
    )
    provider = FakeTts()
    env["provider"] = provider

    first = await _speak(env, notification=note, key="synthetic-tts-first", now=NOW)
    assert first.status == "audio" and first.cache == "generated"
    assert first.audio is not None and first.audio[:4] == b"RIFF"
    assert len(provider.calls) == 1

    rows = await _rows(env["sessionmaker"])
    assert len(rows) == 1
    assert rows[0]["status"] == "active"
    assert rows[0]["expires_at"] == NOW + THIRTY_DAYS
    stored = await env["storage"].read(rows[0]["storage_key"], limit=10_000_000)
    assert stored == first.audio  # the private object is the delivered audio

    counters = await _counters(env["sessionmaker"])
    characters = len(f"Request accepted. {TEXT_HI}")
    assert counters["committed"] == characters * 3_000  # exact: 3,000 micro-INR per character

    second = await _speak(
        env, notification=note, key="synthetic-tts-second", now=NOW + dt.timedelta(hours=1)
    )
    assert second.status == "audio" and second.cache == "hit"
    assert second.audio == first.audio
    assert len(provider.calls) == 1  # the hit submitted nothing
    rows_after = await _rows(env["sessionmaker"])
    assert rows_after[0]["expires_at"] == NOW + THIRTY_DAYS  # a hit never extends retention


# ---- B. Refusals make no provider call and leave no index entry ------------------------------


async def test_missing_voice_consent_is_refused_before_any_submission(env: Any) -> None:
    account = await _account(env["sessionmaker"], env["refs"], voice=False)
    note = await _notification(env["sessionmaker"], user=account)
    provider = FakeTts()
    env["provider"] = provider
    with pytest.raises(AppError) as info:
        await _speak(env, notification=note, key="synthetic-tts-consent", account=account)
    assert info.value.code == "AI_CONSENT_REQUIRED"
    assert provider.calls == []
    assert await _rows(env["sessionmaker"]) == []
    assert (await _counters(env["sessionmaker"]))["reservations"] == 0


async def test_another_users_notification_is_not_found_and_spends_nothing(env: Any) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    provider = FakeTts()
    env["provider"] = provider
    with pytest.raises(NotFound):
        await _speak(env, notification=note, key="synthetic-tts-foreign", account=env["other"])
    assert provider.calls == []
    assert await _rows(env["sessionmaker"]) == []


async def test_missing_notification_is_indistinguishable_from_a_foreign_one(env: Any) -> None:
    provider = FakeTts()
    env["provider"] = provider
    with pytest.raises(NotFound):
        await _speak(env, notification=uuid.uuid4(), key="synthetic-tts-missing")
    assert provider.calls == []


async def test_refused_gate_provider_and_storage_spend_nothing(env: Any) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    provider = FakeTts()
    env["provider"] = provider
    disabled = AIGate.from_settings(ai_enabled=False, ai_disabled_features="")
    with pytest.raises(AIUnavailableError):
        await _speak(env, notification=note, key="synthetic-tts-off", gate=disabled)
    with pytest.raises(AIUnavailableError):
        await tts.synthesize_notification(
            env["sessionmaker"],
            gate=ENABLED,
            provider=None,
            storage=env["storage"],
            account=env["owner"],
            notification_id=note,
            key="synthetic-tts-noprov",
            now=NOW,
            cache_secret=SECRET,
            quota_client=env["redis"],
        )
    with pytest.raises(AIUnavailableError):
        await tts.synthesize_notification(
            env["sessionmaker"],
            gate=ENABLED,
            provider=provider,
            storage=None,
            account=env["owner"],
            notification_id=note,
            key="synthetic-tts-nostore",
            now=NOW,
            cache_secret=SECRET,
            quota_client=env["redis"],
        )
    assert provider.calls == []
    assert await _rows(env["sessionmaker"]) == []


@pytest.mark.no_price
async def test_missing_price_refuses_with_zero_submission(env: Any) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    provider = FakeTts()
    env["provider"] = provider
    with pytest.raises(AIUnavailableError):
        await _speak(env, notification=note, key="synthetic-tts-noprice")
    assert provider.calls == []
    assert await _rows(env["sessionmaker"]) == []


# ---- C. Consent is enforced on every hit and withdrawal invalidates immediately -------------


async def test_withdrawing_voice_consent_denies_hits_and_invalidates_the_audio(env: Any) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    provider = FakeTts()
    env["provider"] = provider
    await _speak(env, notification=note, key="synthetic-tts-pre")
    await consent.withdraw(
        env["sessionmaker"],
        FrozenClock(NOW + dt.timedelta(minutes=5)),
        account=env["owner"],
        purpose=consent.PURPOSE_VOICE_PROCESSING,
        ip_hash="0" * 64,
        agent="synthetic-test-agent",
    )
    rows = await _rows(env["sessionmaker"])
    assert rows[0]["status"] == "invalidated"
    assert rows[0]["invalidation_reason"] == "consent_withdrawn"
    assert rows[0]["deletion_state"] == "pending"
    with pytest.raises(AppError) as info:
        await _speak(
            env, notification=note, key="synthetic-tts-post", now=NOW + dt.timedelta(minutes=6)
        )
    assert info.value.code == "AI_CONSENT_REQUIRED"
    assert len(provider.calls) == 1


# ---- D. Expiry boundary: refused at and after the instant, independent of the sweep ---------


async def test_expiry_is_exact_one_microsecond_before_serves_and_at_the_instant_refuses(
    env: Any,
) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    provider = FakeTts()
    env["provider"] = provider
    await _speak(env, notification=note, key="synthetic-tts-gen")
    expires = (await _rows(env["sessionmaker"]))[0]["expires_at"]

    just_before = await _speak(
        env,
        notification=note,
        key="synthetic-tts-before",
        now=expires - dt.timedelta(microseconds=1),
    )
    assert just_before.cache == "hit"
    assert len(provider.calls) == 1

    at_instant = await _speak(env, notification=note, key="synthetic-tts-at", now=expires)
    assert at_instant.cache == "generated"  # the expired entry is never served
    assert len(provider.calls) == 2


# ---- E. Sweep: physical deletion, durable state, idempotence, accounting untouched ----------


async def test_sweep_deletes_expired_audio_and_leaves_accounting_untouched(env: Any) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    await _speak(env, notification=note, key="synthetic-tts-sweep")
    before = await _counters(env["sessionmaker"])
    expires = (await _rows(env["sessionmaker"]))[0]["expires_at"]
    key = (await _rows(env["sessionmaker"]))[0]["storage_key"]

    first = await tts_cache.sweep_once(env["sessionmaker"], env["storage"], now=expires)
    assert first["invalidated"] == 1 and first["deleted"] == 1
    rows = await _rows(env["sessionmaker"])
    assert rows[0]["status"] == "invalidated"
    assert rows[0]["invalidation_reason"] == "expired"
    assert rows[0]["deletion_state"] == "deleted"
    with pytest.raises(FileNotFoundError):
        await env["storage"].read(key, limit=10)

    again = await tts_cache.sweep_once(env["sessionmaker"], env["storage"], now=expires)
    assert again == {"invalidated": 0, "deleted": 0, "failed": 0, "alerts": 0, "lease_lost": 0}
    assert await _counters(env["sessionmaker"]) == before


async def test_sweep_invalidates_audio_whose_source_notification_is_gone(env: Any) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    await _speak(env, notification=note, key="synthetic-tts-source")
    async with UnitOfWork(env["sessionmaker"]) as uow:
        await uow.session.execute(text("DELETE FROM notifications WHERE id = :id"), {"id": note})
    with pytest.raises(NotFound):
        await _speak(env, notification=note, key="synthetic-tts-gone")
    summary = await tts_cache.sweep_once(
        env["sessionmaker"], env["storage"], now=NOW + dt.timedelta(hours=2)
    )
    assert summary["invalidated"] == 1 and summary["deleted"] == 1
    assert (await _rows(env["sessionmaker"]))[0]["invalidation_reason"] == "source_unavailable"


async def test_failed_deletion_is_retried_with_backoff_until_confirmed(env: Any) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    await _speak(env, notification=note, key="synthetic-tts-retry")
    await consent.withdraw(
        env["sessionmaker"],
        FrozenClock(NOW),
        account=env["owner"],
        purpose=consent.PURPOSE_AI_PROCESSING,
        ip_hash="0" * 64,
        agent=None,
    )
    failing = FailingStorage(env["storage"], fail_delete=True)
    first = await tts_cache.sweep_once(
        env["sessionmaker"], failing, now=NOW + dt.timedelta(minutes=1)
    )
    assert first["failed"] == 1 and first["deleted"] == 0
    row = (await _rows(env["sessionmaker"]))[0]
    assert row["deletion_state"] == "pending"
    assert row["deletion_attempts"] == 1
    assert row["next_attempt_at"] > NOW + dt.timedelta(minutes=1)

    too_early = await tts_cache.sweep_once(
        env["sessionmaker"], env["storage"], now=NOW + dt.timedelta(minutes=1, seconds=10)
    )
    assert too_early["deleted"] == 0
    later = await tts_cache.sweep_once(
        env["sessionmaker"], env["storage"], now=NOW + dt.timedelta(hours=2)
    )
    assert later["deleted"] == 1
    assert (await _rows(env["sessionmaker"]))[0]["deletion_state"] == "deleted"


async def test_orphaned_pending_entry_is_invalidated_and_its_absent_key_is_idempotent(
    env: Any,
) -> None:
    async with UnitOfWork(env["sessionmaker"]) as uow:
        await tts_cache.insert_pending(
            uow.session,
            row_id=uuid.uuid4(),
            account=env["owner"],
            source=tts_cache.CacheSource(
                kind="notification",
                source_id=uuid.uuid4(),
                text_sha256="a" * 64,
                locale="hi",
                provider_language="hi-IN",
                template_version=1,
            ),
            digest="b" * 64,
            storage_key="final/" + "c" * 64,
            speaker="shubh",
            model="bulbul:v3",
            sample_rate_hz=22050,
            characters=10,
            now=NOW,
        )
    summary = await tts_cache.sweep_once(
        env["sessionmaker"], env["storage"], now=NOW + dt.timedelta(hours=1)
    )
    assert summary["invalidated"] == 1 and summary["deleted"] == 1
    row = (await _rows(env["sessionmaker"]))[0]
    assert row["invalidation_reason"] == "generation_failed"
    assert row["deletion_state"] == "deleted"


# ---- F. Failure paths: accounting follows the provider outcome, never the cache ---------------


async def test_unknown_provider_outcome_fails_closed_and_keeps_its_exposure(env: Any) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    provider = FakeTts(error=ProviderFailureError(FailureKind.READ_TIMEOUT))
    env["provider"] = provider
    outcome = await _speak(env, notification=note, key="synthetic-tts-unknown")
    assert outcome.status == "fallback" and outcome.reason == "unknown_outcome"
    assert outcome.audio is None
    row = (await _rows(env["sessionmaker"]))[0]
    assert row["status"] == "invalidated" and row["invalidation_reason"] == "generation_failed"
    counters = await _counters(env["sessionmaker"])
    assert counters["unknown"] > 0  # the possibly-sent attempt keeps its exposure


async def test_proven_unsent_failure_releases_the_reservation_and_submits_no_audio(
    env: Any,
) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    env["provider"] = FakeTts(error=ProviderFailureError(FailureKind.DNS_OR_CONNECT))
    outcome = await _speak(env, notification=note, key="synthetic-tts-unsent")
    assert outcome.status == "fallback" and outcome.reason == "not_sent"
    counters = await _counters(env["sessionmaker"])
    assert counters["committed"] == 0 and counters["reserved"] == 0 and counters["unknown"] == 0


async def test_concurrent_identical_request_is_refused_without_a_second_submission(
    env: Any,
) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    provider = FakeTts()
    env["provider"] = provider
    async with UnitOfWork(env["sessionmaker"]) as uow:
        speakable = await tts_sources.resolve(
            uow.session, kind="notification", account=env["owner"], source_id=note
        )
    assert speakable is not None
    digest = tts_cache.cache_digest(
        SECRET,
        account=env["owner"],
        source=speakable.cache,
        speaker="shubh",
        model="bulbul:v3",
        sample_rate_hz=22050,
    )
    async with UnitOfWork(env["sessionmaker"]) as uow:
        await tts_cache.insert_pending(
            uow.session,
            row_id=uuid.uuid4(),
            account=env["owner"],
            source=speakable.cache,
            digest=digest,
            storage_key="final/" + "d" * 64,
            speaker="shubh",
            model="bulbul:v3",
            sample_rate_hz=22050,
            characters=10,
            now=NOW,
        )
    outcome = await _speak(env, notification=note, key="synthetic-tts-dup")
    assert outcome.status == "fallback" and outcome.reason == "generation_in_progress"
    assert provider.calls == []
    assert (await _counters(env["sessionmaker"]))["reservations"] == 0


async def test_storage_write_failure_falls_back_and_invalidates_the_entry(env: Any) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    provider = FakeTts()
    env["provider"] = provider
    failing = FailingStorage(env["storage"], fail_put=True)
    outcome = await _speak(env, notification=note, key="synthetic-tts-write", storage=failing)
    assert outcome.status == "fallback" and outcome.reason == "storage_unavailable"
    assert len(provider.calls) == 1  # the provider was called and billed
    row = (await _rows(env["sessionmaker"]))[0]
    assert row["status"] == "invalidated"


# ---- G. The database refuses expiry extension and row deletion for the writer too ------------


async def test_database_refuses_expiry_extension_and_deletion_of_audio_rows(env: Any) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    await _speak(env, notification=note, key="synthetic-tts-db")
    with pytest.raises(DBAPIError, match=r"immutable|retained|insufficient"):
        async with UnitOfWork(env["sessionmaker"]) as uow:
            await uow.session.execute(
                text("UPDATE ai_tts_audio SET expires_at = expires_at + interval '1 day'")
            )
    with pytest.raises(DBAPIError, match=r"retained|insufficient"):
        async with UnitOfWork(env["sessionmaker"]) as uow:
            await uow.session.execute(text("DELETE FROM ai_tts_audio"))
    assert len(await _rows(env["sessionmaker"])) == 1


# ---- H. The real Sarvam adapter sends the approved wire request and stores nothing extra ------


async def test_real_adapter_sends_the_approved_request_and_returns_decoded_wav(env: Any) -> None:
    import base64
    import json

    import httpx
    from app.modules.ai.sarvam.provider import SarvamTtsProvider
    from app.modules.ai.sarvam.transport import RetryPolicy, SarvamTransport

    seen: list[dict[str, Any]] = []
    audio = wav_bytes(8_000)

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        body = json.dumps({"request_id": "synthetic", "audios": [base64.b64encode(audio).decode()]})
        return httpx.Response(200, content=body.encode())

    async def no_sleep(_: float) -> None:
        return None

    transport = SarvamTransport(
        api_key="synthetic-key-not-real",
        transport=httpx.MockTransport(handler),
        retry=RetryPolicy(max_attempts=2, backoff_seconds=0.0),
        sleep=no_sleep,
    )
    provider = SarvamTtsProvider(transport)
    note = await _notification(
        env["sessionmaker"], user=env["owner"], language="hi", title="सूचना", body="पुष्टि हो गई है।"
    )
    env["provider"] = provider
    outcome = await _speak(env, notification=note, key="synthetic-tts-wire")
    assert outcome.status == "audio" and outcome.audio == audio
    (payload,) = seen
    assert payload["model"] == "bulbul:v3"
    assert payload["speaker"] == "shubh"
    assert payload["language_code"] == "hi-IN"
    assert payload["enable_cached_responses"] is False
    assert payload["speech_sample_rate"] == 22050
    assert payload["output_audio_codec"] == "wav"
    await provider.aclose()
