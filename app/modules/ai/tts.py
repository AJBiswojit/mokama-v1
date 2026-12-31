"""Authenticated private text-to-speech for notifications (Prompt 19, Batch 19C-2, D-19-M).

Flow (no external call inside an open transaction):

1. Feature gate, configured provider and storage, quota store. Refusals spend nothing.
2. Source resolution on the server: the caller's own notification, text from its frozen reviewed
   rendering. Another user's notification is "not found", the same as a missing one.
3. Read-only consent pre-check: AI processing and voice processing, both current.
4. Quota: one request, charged once. Cache hits are charged too, by policy.
5. Cache hit: a live, unexpired row for this recipient. Consent and source are re-checked, then the
   object is read and consent is re-checked again before delivery. Nothing is submitted.
6. Cache miss: a reservation for the characters, and a pending index row, in one transaction. A
   second live entry for the same digest is refused, so concurrent identical requests cannot both
   submit.
7. Lease, circuit-breaker admission, and a durable attempt per wire attempt. Only proven-unsent
   failures are retried, and each retry repeats the checks.
8. Provider call outside every transaction, then settlement at the exact billable characters.
9. Object written under a fresh random key, then activated in a transaction that re-checks consent.
   Any failure invalidates the pending row, and the sweep removes whatever was written.

Audio is returned only to the authorised caller. It is never placed in a log, an audit record or an
idempotency response. A replayed key returns a fallback and never submits again.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from sqlalchemy.exc import IntegrityError

from app.core.errors import AppError, NotFound
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.db.models.enums import AIFeature
from app.modules.ai import budget, consent, quota, repository, speech, tts_cache, tts_sources
from app.modules.ai.budget import AIUnavailableError, Bound
from app.modules.ai.circuit import CircuitBreaker
from app.modules.ai.gate import AIGate
from app.modules.ai.identity import intent_fingerprint, scoped_reservation_key
from app.modules.ai.outputs import StrictModel
from app.modules.ai.pricing import Feature, tts_cost_micro_inr
from app.modules.ai.providers import NotSentError
from app.modules.ai.sarvam.admission import assert_expenditure_allowed
from app.modules.ai.sarvam.contract import (
    TTS_APPROVED_SPEAKERS,
    TTS_MAX_DECODED_AUDIO_BYTES,
    TTS_MODEL,
    TTS_SAMPLE_RATE_HZ,
    AppLocale,
)
from app.modules.ai.sarvam.failures import ProviderFailureError
from app.modules.ai.sarvam.tts import TtsResult
from app.modules.users.storage import new_key

logger = get_logger(__name__)

PROVIDER = "sarvam"
#: One logical request, across its proven-unsent retries. Below the lease TTL so a live owner
#: never loses its lease mid-request.
PROVIDER_TIMEOUT_SECONDS = 60.0
PROMPT_VERSION = "tts_v1"
#: The only approved speaker for this batch (contract). Asserted, not configurable per request.
SPEAKER = "shubh"
if SPEAKER not in TTS_APPROVED_SPEAKERS:  # pragma: no cover - contract invariant
    raise RuntimeError("TTS speaker is not approved")

Clock = Callable[[], dt.datetime]


class TtsProvider(Protocol):
    """Injected text-to-speech provider. Production has no silent fake substitute."""

    max_attempts: int

    async def synthesize(
        self,
        *,
        text: str,
        locale: AppLocale,
        speaker: str,
        timeout_seconds: float,
        before_attempt: Callable[[int], Awaitable[None]] | None = None,
    ) -> TtsResult: ...


class TtsOutcome(StrictModel):
    status: str  # "audio" or "fallback"
    audio: bytes | None = None
    reason: str | None = None
    cache: str | None = None  # "hit" or "generated"
    locale: str | None = None


def _fallback(reason: str) -> TtsOutcome:
    return TtsOutcome(status="fallback", reason=reason)


def _both() -> tuple[str, str]:
    return (consent.PURPOSE_AI_PROCESSING, consent.PURPOSE_VOICE_PROCESSING)


async def _require_both(session: Any, account: uuid.UUID, *, production: bool) -> None:
    for purpose in _both():
        await consent.require_granted(session, account, purpose, production=production)


async def _load_source(
    sessionmaker: Any, account: uuid.UUID, notification_id: uuid.UUID
) -> tts_sources.SpeakableSource | None:
    async with UnitOfWork(sessionmaker) as uow:
        return await tts_sources.resolve(
            uow.session,
            kind=tts_sources.NOTIFICATION_KIND,
            account=account,
            source_id=notification_id,
        )


async def _invalidate(
    sessionmaker: Any,
    *,
    row_ids: list[uuid.UUID] | None = None,
    account: uuid.UUID | None = None,
    reason: str,
    now: dt.datetime,
) -> None:
    """Invalidate index rows in their own transaction. Shielded: it always completes."""

    async def run() -> None:
        async with UnitOfWork(sessionmaker) as uow:
            if account is not None:
                await tts_cache.invalidate_account(
                    uow.session, account=account, reason=reason, now=now
                )
            for row_id in row_ids or []:
                await tts_cache.invalidate_one(uow.session, row_id=row_id, reason=reason, now=now)

    await speech._run_to_completion(run())


async def _serve_hit(
    sessionmaker: Any,
    storage: Any,
    *,
    account: uuid.UUID,
    digest: str,
    source_id: uuid.UUID,
    production: bool,
    now: dt.datetime,
) -> bytes | None:
    """Return the cached bytes, or ``None`` when no servable object exists.

    Consent refusals raise. They are not converted into a silent miss.
    """
    async with UnitOfWork(sessionmaker) as uow:
        row = await tts_cache.find_active(
            uow.session, account=account, digest=digest, source_id=source_id, now=now
        )
        if row is None:
            # Free the live slot for a fresh generation if an expired row still holds it.
            await tts_cache.expire_stale_for(
                uow.session, account=account, digest=digest, source_id=source_id, now=now
            )
            return None
        await _require_both(uow.session, account, production=production)
        row_id, storage_key = row.id, row.storage_key
        # The source must still exist for this recipient at delivery time.
        still = await tts_sources.resolve(
            uow.session,
            kind=tts_sources.NOTIFICATION_KIND,
            account=account,
            source_id=source_id,
        )
        if still is None:
            await tts_cache.invalidate_one(
                uow.session, row_id=row_id, reason="source_unavailable", now=now
            )
            return None

    data: bytes
    try:
        data = bytes(await storage.read(storage_key, limit=TTS_MAX_DECODED_AUDIO_BYTES))
    except Exception:
        data = b""
    if not data or len(data) > TTS_MAX_DECODED_AUDIO_BYTES:
        await _invalidate(sessionmaker, row_ids=[row_id], reason="orphaned", now=now)
        return None

    # Re-check immediately before delivery. Withdrawal committed in the meantime refuses here.
    async with UnitOfWork(sessionmaker) as uow:
        row = await tts_cache.find_active(
            uow.session, account=account, digest=digest, source_id=source_id, now=now
        )
        if row is None:
            return None
        await _require_both(uow.session, account, production=production)
    return data


async def _authorise(
    sessionmaker: Any,
    *,
    gate: AIGate,
    account: uuid.UUID,
    production: bool,
    reservation_id: uuid.UUID,
    price_version_id: uuid.UUID,
    fingerprint: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Transaction: both consents, kill switch, price admissibility and a durable attempt."""
    async with UnitOfWork(sessionmaker) as uow:
        await _require_both(uow.session, account, production=production)
        price = await repository.price_row(uow.session, price_version_id)
        assert_expenditure_allowed(gate, AIFeature.TTS, price, now=now)
        return await budget.begin_attempt(
            uow.session, reservation_id=reservation_id, fingerprint=fingerprint, now=now
        )


async def synthesize_notification(
    sessionmaker: Any,
    *,
    gate: AIGate,
    provider: TtsProvider | None,
    storage: Any,
    account: uuid.UUID,
    notification_id: uuid.UUID,
    key: str,
    now: dt.datetime,
    cache_secret: bytes,
    production: bool = False,
    quota_client: Any | None = None,
    clock: Clock | None = None,
) -> TtsOutcome:
    """Speak one of the caller's own notifications. Returns audio or the manual fallback.

    Raises the standard envelope for refusals the caller can act on: 404 when the notification is
    not the caller's, 403 ``AI_CONSENT_REQUIRED``, 409 ``AI_CONSENT_VERSION_OUTDATED``, 429 for the
    quota, and ``AI_UNAVAILABLE`` for the gate, provider, storage or budget.
    """
    gate.require(AIFeature.TTS)
    if provider is None:
        raise AIUnavailableError(details={"reason": "provider_not_configured"})
    if storage is None:
        raise AIUnavailableError(details={"reason": "storage_unconfigured"})
    if quota_client is None:
        raise AIUnavailableError(details={"reason": "quota_store_unavailable"})
    current: Clock = clock if clock is not None else (lambda: now)

    try:
        source = await _load_source(sessionmaker, account, notification_id)
    except tts_sources.SourceRefusedError as exc:
        return _fallback(exc.reason)
    if source is None:
        raise NotFound(details={"reason": "notification_not_found"})

    # Read-only pre-check: a refused caller never spends quota, a lease or a reservation.
    for purpose in _both():
        await consent.require_state(sessionmaker, account, purpose, production=production)

    reservation_key = scoped_reservation_key(
        account=account, feature=Feature.TTS.value, client_key=key
    )
    charged = await quota.charge(
        quota_client,
        policy=quota.TTS_HOURLY,
        account=account,
        op=quota.operation_digest(reservation_key),
        now=now,
    )

    digest = tts_cache.cache_digest(
        cache_secret,
        account=account,
        source=source.cache,
        speaker=SPEAKER,
        model=TTS_MODEL,
        sample_rate_hz=TTS_SAMPLE_RATE_HZ,
    )

    try:
        hit = await _serve_hit(
            sessionmaker,
            storage,
            account=account,
            digest=digest,
            source_id=source.cache.source_id,
            production=production,
            now=current(),
        )
    except BaseException:
        # Refused before any delivery and before any provider submission: no audio is returned,
        # no provider request was made and no reservation exists, so the charge this request
        # made is released. The release only removes this request's own charge (token-owned).
        await quota.refund(quota_client, charged)
        raise
    if hit is not None:
        return TtsOutcome(status="audio", audio=hit, cache="hit", locale=source.locale.value)

    return await _generate(
        sessionmaker,
        gate=gate,
        provider=provider,
        storage=storage,
        account=account,
        source=source,
        digest=digest,
        reservation_key=reservation_key,
        charged=charged,
        key=key,
        now=now,
        current=current,
        production=production,
        quota_client=quota_client,
        cache_secret=cache_secret,
    )


async def _generate(
    sessionmaker: Any,
    *,
    gate: AIGate,
    provider: TtsProvider,
    storage: Any,
    account: uuid.UUID,
    source: tts_sources.SpeakableSource,
    digest: str,
    reservation_key: str,
    charged: quota.Charge,
    key: str,
    now: dt.datetime,
    current: Clock,
    production: bool,
    quota_client: Any,
    cache_secret: bytes,
) -> TtsOutcome:
    characters = len(source.text)
    storage_key = new_key("final")
    row_id = uuid.uuid4()
    intent = intent_fingerprint(
        feature=Feature.TTS.value,
        provider=PROVIDER,
        model=TTS_MODEL,
        resource=str(source.cache.source_id),
        text=digest,
        params={
            "speaker": SPEAKER,
            "sample_rate_hz": TTS_SAMPLE_RATE_HZ,
            "locale": source.locale.value,
            "template_version": source.cache.template_version,
            "characters": characters,
            "prompt": PROMPT_VERSION,
        },
    )

    # Transaction 1: consent, reservation for the worst case, and the pending index entry.
    try:
        async with UnitOfWork(sessionmaker) as uow:
            await _require_both(uow.session, account, production=production)
            reservation = await budget.reserve(
                uow.session,
                key=reservation_key,
                feature=Feature.TTS,
                provider=PROVIDER,
                model=TTS_MODEL,
                bound=Bound(characters=characters),
                max_attempts=provider.max_attempts,
                now=now,
                enabled=True,
                intent=intent,
            )
            if not reservation["replayed"]:
                await tts_cache.insert_pending(
                    uow.session,
                    row_id=row_id,
                    account=account,
                    source=source.cache,
                    digest=digest,
                    storage_key=storage_key,
                    speaker=SPEAKER,
                    model=TTS_MODEL,
                    sample_rate_hz=TTS_SAMPLE_RATE_HZ,
                    characters=characters,
                    now=now,
                )
    except IntegrityError:
        # A live entry for this digest exists (a concurrent identical request). Nothing new is
        # reserved or submitted, because the failed transaction rolled back.
        await quota.refund(quota_client, charged)
        return _fallback("generation_in_progress")
    except AppError:
        await quota.refund(quota_client, charged)
        raise
    if reservation["replayed"]:
        await quota.refund(quota_client, charged)
        return _fallback("replay_not_resubmitted")

    lease = await quota.acquire_stt_lease(quota_client, account=account, now=now)
    try:
        return await _submit(
            sessionmaker,
            gate=gate,
            provider=provider,
            storage=storage,
            account=account,
            source=source,
            digest=digest,
            storage_key=storage_key,
            row_id=row_id,
            reservation=reservation,
            charged=charged,
            lease=lease,
            now=now,
            current=current,
            production=production,
            quota_client=quota_client,
            characters=characters,
        )
    finally:
        await speech._run_to_completion(quota.release_stt_lease(quota_client, lease))


async def _submit(
    sessionmaker: Any,
    *,
    gate: AIGate,
    provider: TtsProvider,
    storage: Any,
    account: uuid.UUID,
    source: tts_sources.SpeakableSource,
    digest: str,
    storage_key: str,
    row_id: uuid.UUID,
    reservation: dict[str, Any],
    charged: quota.Charge,
    lease: quota.SttLease,
    now: dt.datetime,
    current: Clock,
    production: bool,
    quota_client: Any,
    characters: int,
) -> TtsOutcome:
    ledger = speech._Ledger(reservation["id"])
    breaker = CircuitBreaker(quota_client, provider=PROVIDER, feature=Feature.TTS.value)

    async def authorise() -> dict[str, Any]:
        return await _authorise(
            sessionmaker,
            gate=gate,
            account=account,
            production=production,
            reservation_id=ledger.reservation_id,
            price_version_id=reservation["price_version_id"],
            fingerprint=digest,
            now=current(),
        )

    # Admission: lease, breaker, first durable attempt. Any refusal here is provably unsent.
    try:
        await speech._require_lease(quota_client, lease)
        ledger.probe = await breaker.allow(current())
        attempt = await authorise()
        ledger.attempt_id = attempt["attempt_id"]
    except AppError:
        await speech._release_refused(sessionmaker, ledger, breaker, current())
        await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
        await quota.refund(quota_client, charged)
        raise

    async def before_attempt(attempt_no: int) -> None:
        """Runs before every wire attempt after the first. Only proven-unsent retries reach it."""
        if attempt_no == 1:
            return
        previous = ledger.attempt_id
        if previous is not None:
            async with UnitOfWork(sessionmaker) as uow:
                await budget.record_pre_send_failure(
                    uow.session, attempt_id=previous, now=current()
                )
            ledger.attempt_id = None
        if ledger.probe is not None:
            await breaker.record(ledger.probe, success=False, now=current())
            ledger.probe = None
        await speech._require_lease(quota_client, lease)
        ledger.probe = await breaker.allow(current())
        attempt_row = await authorise()
        ledger.attempt_id = attempt_row["attempt_id"]

    # Provider call: outside every transaction. The quota charge stays: submission was authorised.
    try:
        result = await provider.synthesize(
            text=source.text,
            locale=source.locale,
            speaker=SPEAKER,
            timeout_seconds=PROVIDER_TIMEOUT_SECONDS,
            before_attempt=before_attempt,
        )
    except AppError:
        await speech._release_refused(sessionmaker, ledger, breaker, current())
        await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
        raise
    except (NotSentError, ProviderFailureError) as exc:
        proven_unsent = isinstance(exc, NotSentError) or exc.proven_not_sent
        if proven_unsent and ledger.attempt_id is not None:
            async with UnitOfWork(sessionmaker) as uow:
                await budget.record_pre_send_failure(
                    uow.session, attempt_id=ledger.attempt_id, now=current()
                )
            ledger.attempt_id = None
            await speech._record_failure(breaker, ledger, current())
            async with UnitOfWork(sessionmaker) as uow:
                await budget.release_unauthorised(
                    uow.session,
                    reservation_id=ledger.reservation_id,
                    now=current(),
                    reason="not_sent_attempts_exhausted",
                )
            await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
            return _fallback("not_sent")
        await speech._record_failure(breaker, ledger, current())
        await speech._mark_unknown(sessionmaker, ledger, current())
        await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
        return _fallback("unknown_outcome")
    except asyncio.CancelledError:
        await speech._settle_cancelled(sessionmaker, breaker, ledger, current)
        await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
        raise
    except Exception:
        await speech._record_failure(breaker, ledger, current())
        await speech._mark_unknown(sessionmaker, ledger, current())
        await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
        return _fallback("unknown_outcome")

    if ledger.probe is not None:
        await breaker.record(ledger.probe, success=True, now=current())
        ledger.probe = None

    # Settlement at the exact billable characters, under the admitted price version.
    settled_attempt = ledger.attempt_id
    if settled_attempt is None:
        raise AIUnavailableError(details={"reason": "attempt_missing"})
    try:
        async with UnitOfWork(sessionmaker) as uow:
            price = await repository.price_row(uow.session, reservation["price_version_id"])
            actual = tts_cost_micro_inr(price, characters=characters)
            settled = await budget.record_success(
                uow.session, attempt_id=settled_attempt, actual_micro_inr=actual, now=current()
            )
    except asyncio.CancelledError:
        await speech._settle_cancelled(sessionmaker, breaker, ledger, current)
        await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
        raise
    except Exception as exc:
        logger.error("ai_tts_settlement_failed", error_type=type(exc).__name__)
        await speech._mark_unknown(sessionmaker, ledger, current())
        await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
        return _fallback("accounting_failed")
    if settled["state"] != "committed":
        await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
        return _fallback("usage_over_reservation")

    # Store under the fresh random key. A failure here leaves at most an object that the sweep
    # removes, because the row is invalidated.
    wav = result.wav
    try:
        await storage.put_final(storage_key, wav)
    except Exception:
        await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
        return _fallback("storage_unavailable")

    # Activation transaction: consent is re-checked, so withdrawal during generation refuses here.
    try:
        async with UnitOfWork(sessionmaker) as uow:
            await _require_both(uow.session, account, production=production)
            activated = await tts_cache.activate(
                uow.session, row_id=row_id, byte_size=len(wav), now=current()
            )
    except AppError:
        await _invalidate(sessionmaker, row_ids=[row_id], reason="consent_withdrawn", now=now)
        raise
    if not activated:
        await _invalidate(sessionmaker, row_ids=[row_id], reason="generation_failed", now=now)
        return _fallback("activation_failed")
    return TtsOutcome(status="audio", audio=wav, cache="generated", locale=source.locale.value)


__all__ = [
    "PROVIDER_TIMEOUT_SECONDS",
    "SPEAKER",
    "TtsOutcome",
    "TtsProvider",
    "synthesize_notification",
]
