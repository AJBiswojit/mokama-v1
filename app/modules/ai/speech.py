"""Authenticated speech-to-text service (Prompt 19, Batch 19C-1).

Flow (no external call inside an open transaction):

1. Feature gate, then local audio validation. Refusals spend nothing and reach no provider.
2. Read-only consent pre-check for AI processing and voice processing.
3. Account and global concurrency leases (Redis, owned tokens, bounded expiry). Always released.
4. One atomic quota charge: one request and the validated billable seconds, together.
5. Transaction 1: monetary reservation for ``max_attempts`` worst-case attempts (idempotent).
6. Circuit-breaker admission, then transaction 2: consent, price admissibility and a durable
   attempt per wire attempt.
7. Provider call. Only proven-unsent failures are retried, and each retry repeats step 6.
8. Settlement, or UNKNOWN for any outcome that may have reached the provider.

The transcript is returned to the caller only. It is never stored, logged or put in an
idempotency response. A replayed key returns the manual fallback and never submits again.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from app.core.errors import AppError, ValidationFailed
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.db.models.enums import AIFeature
from app.modules.ai import budget, consent, quota, repository
from app.modules.ai.budget import AIUnavailableError, Bound
from app.modules.ai.circuit import CircuitBreaker, Probe
from app.modules.ai.gate import AIGate
from app.modules.ai.identity import intent_fingerprint, scoped_reservation_key
from app.modules.ai.outputs import StrictModel
from app.modules.ai.pricing import Feature, stt_cost_micro_inr
from app.modules.ai.providers import NotSentError
from app.modules.ai.sarvam.admission import assert_expenditure_allowed
from app.modules.ai.sarvam.contract import PROVIDER_LANGUAGE, STT_MODE, STT_MODEL, AppLocale
from app.modules.ai.sarvam.failures import ProviderFailureError
from app.modules.ai.sarvam.stt import SttResult, inspect_wav

logger = get_logger(__name__)

PROVIDER = "sarvam"
#: Total time for one logical request, across its proven-unsent retries. Must stay below
#: ``quota.STT_LEASE_TTL_MS`` so a live owner never loses its lease mid-request.
PROVIDER_TIMEOUT_SECONDS = 60.0
PROMPT_VERSION = "stt_v1"

BeforeAttempt = Callable[[int], Awaitable[None]]


class SpeechProvider(Protocol):
    """Injected speech-to-text provider. A failed production provider is never swapped for a fake.

    Fakes are injected only by tests; production has no silent substitute.
    """

    max_attempts: int

    async def transcribe(
        self,
        *,
        audio: bytes,
        media_type: str,
        locale: AppLocale,
        timeout_seconds: float,
        before_attempt: BeforeAttempt | None = None,
    ) -> SttResult: ...


class SpeechOutcome(StrictModel):
    status: str  # "transcript" or "manual_fallback"
    transcript: str | None = None
    locale: str | None = None
    reason: str | None = None
    # Language metadata is reported, never translated or scored by MoKama. A transcript whose
    # detected language differs from the requested one, or is undetermined, is returned for
    # review only. Downstream parsing must not run on it without explicit user confirmation.
    requested_language: str | None = None
    detected_language: str | None = None
    review_required: bool = False
    review_reason: str | None = None


def audio_fingerprint(secret: bytes, audio: bytes) -> str:
    """Keyed fingerprint of the audio. It identifies a replay without revealing or allowing a
    guess of the content, because an unkeyed hash of a short clip could be confirmed by a guess."""
    return hmac.new(secret, b"stt-audio:v1\x00" + audio, hashlib.sha256).hexdigest()


class _Ledger:
    def __init__(self, reservation_id: uuid.UUID) -> None:
        self.reservation_id = reservation_id
        self.attempt_id: uuid.UUID | None = None
        self.probe: Probe | None = None


def _both_purposes() -> tuple[str, str]:
    return (consent.PURPOSE_AI_PROCESSING, consent.PURPOSE_VOICE_PROCESSING)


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
        for purpose in _both_purposes():
            await consent.require_granted(uow.session, account, purpose, production=production)
        price = await repository.price_row(uow.session, price_version_id)
        assert_expenditure_allowed(gate, AIFeature.STT, price, now=now)
        return await budget.begin_attempt(
            uow.session, reservation_id=reservation_id, fingerprint=fingerprint, now=now
        )


async def _require_lease(quota_client: Any, lease: quota.SttLease) -> None:
    """Refuse before any new attempt unless this request still owns the account lease."""
    if not await quota.stt_lease_held(quota_client, lease):
        raise AIUnavailableError(details={"reason": "stt_lease_superseded"})


async def _release_refused(
    sessionmaker: Any, ledger: _Ledger, breaker: CircuitBreaker, now: dt.datetime
) -> None:
    if ledger.probe is not None:
        await breaker.abandon(ledger.probe, now=now)
        ledger.probe = None
    async with UnitOfWork(sessionmaker) as uow:
        await budget.release_unauthorised(
            uow.session, reservation_id=ledger.reservation_id, now=now
        )


async def _mark_unknown(sessionmaker: Any, ledger: _Ledger, now: dt.datetime) -> None:
    if ledger.attempt_id is None:
        return
    try:
        async with UnitOfWork(sessionmaker) as uow:
            await budget.record_unknown(uow.session, attempt_id=ledger.attempt_id, now=now)
    except Exception as exc:  # the stale-attempt sweep is the backstop
        logger.error("ai_stt_unknown_mark_failed", error_type=type(exc).__name__)
    finally:
        ledger.attempt_id = None


async def _run_to_completion(awaitable: Awaitable[None]) -> None:
    """Finish cleanup even if this task is cancelled again while it waits.

    The cleanup runs as its own task and is never abandoned. A cancellation seen while waiting is
    re-raised once the cleanup has finished, so the caller still observes it.
    """
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()  # surfaces a non-cancellation error from the cleanup
    if cancelled:
        raise asyncio.CancelledError()


async def _settle_cancelled(
    sessionmaker: Any,
    breaker: CircuitBreaker,
    ledger: _Ledger,
    current: Callable[[], dt.datetime],
) -> None:
    async def settle() -> None:
        await _mark_unknown(sessionmaker, ledger, current())
        await _record_failure(breaker, ledger, current())

    await _run_to_completion(settle())


async def _record_failure(breaker: CircuitBreaker, ledger: _Ledger, now: dt.datetime) -> None:
    if ledger.probe is not None:
        await breaker.record(ledger.probe, success=False, now=now)
        ledger.probe = None


def _refuse_audio(reason: str) -> ValidationFailed:
    return ValidationFailed(details={"errors": [{"field": "audio", "reason": reason}]})


async def transcribe_speech(
    sessionmaker: Any,
    *,
    gate: AIGate,
    provider: SpeechProvider | None,
    account: uuid.UUID,
    audio: bytes,
    media_type: str,
    locale: AppLocale,
    key: str,
    now: dt.datetime,
    audio_secret: bytes,
    production: bool = False,
    quota_client: Any | None = None,
    clock: Callable[[], dt.datetime] | None = None,
    after_admission: Callable[[], Awaitable[None]] | None = None,
    after_authorisation: Callable[[], Awaitable[None]] | None = None,
) -> SpeechOutcome:
    """Transcribe one WAV clip for an authenticated employer. Returns a transcript or the manual
    fallback. Raises the standard envelope for refusals that the caller can correct."""
    gate.require(AIFeature.STT)
    if provider is None:
        raise AIUnavailableError(details={"reason": "provider_not_configured"})
    if quota_client is None:
        raise AIUnavailableError(details={"reason": "quota_store_unavailable"})

    # 1. Local validation. Nothing is spent and nothing is sent when this refuses.
    try:
        info = inspect_wav(audio, media_type)
    except ProviderFailureError as exc:
        raise _refuse_audio("unsupported_or_invalid_audio") from exc
    seconds = info.billed_seconds
    current: Callable[[], dt.datetime] = clock if clock is not None else (lambda: now)

    audio_mac = audio_fingerprint(audio_secret, audio)
    reservation_key = scoped_reservation_key(
        account=account, feature=Feature.STT.value, client_key=key
    )
    intent = intent_fingerprint(
        feature=Feature.STT.value,
        provider=PROVIDER,
        model=STT_MODEL,
        resource=None,
        text=audio_mac,
        params={
            "mode": STT_MODE,
            "language": PROVIDER_LANGUAGE[locale],
            "billed_seconds": seconds,
            "prompt": PROMPT_VERSION,
        },
    )

    # 2. Read-only consent pre-check: a refused caller never spends quota or a lease.
    for purpose in _both_purposes():
        await consent.require_state(sessionmaker, account, purpose, production=production)

    # 3. Concurrency leases. Released on every path below.
    lease = await quota.acquire_stt_lease(quota_client, account=account, now=now)
    try:
        return await _admitted_flow(
            sessionmaker,
            gate=gate,
            provider=provider,
            lease=lease,
            account=account,
            audio=audio,
            media_type=media_type,
            locale=locale,
            now=now,
            current=current,
            seconds=seconds,
            audio_mac=audio_mac,
            reservation_key=reservation_key,
            intent=intent,
            production=production,
            quota_client=quota_client,
            after_admission=after_admission,
            after_authorisation=after_authorisation,
        )
    finally:
        await _run_to_completion(quota.release_stt_lease(quota_client, lease))


async def _admitted_flow(
    sessionmaker: Any,
    *,
    gate: AIGate,
    provider: SpeechProvider,
    lease: quota.SttLease,
    account: uuid.UUID,
    audio: bytes,
    media_type: str,
    locale: AppLocale,
    now: dt.datetime,
    current: Callable[[], dt.datetime],
    seconds: int,
    audio_mac: str,
    reservation_key: str,
    intent: str,
    production: bool,
    quota_client: Any,
    after_admission: Callable[[], Awaitable[None]] | None,
    after_authorisation: Callable[[], Awaitable[None]] | None,
) -> SpeechOutcome:
    # 4. Quota: one request and the billable seconds, charged atomically.
    op = quota.operation_digest(reservation_key)
    charged = await quota.charge_stt(quota_client, account=account, op=op, now=now, seconds=seconds)

    # 5. Transaction 1: monetary admission for every attempt the provider may make.
    bound = Bound(seconds=seconds)
    try:
        async with UnitOfWork(sessionmaker) as uow:
            for purpose in _both_purposes():
                await consent.require_granted(uow.session, account, purpose, production=production)
            reservation = await budget.reserve(
                uow.session,
                key=reservation_key,
                feature=Feature.STT,
                provider=PROVIDER,
                model=STT_MODEL,
                bound=bound,
                max_attempts=provider.max_attempts,
                now=now,
                enabled=True,
                intent=intent,
            )
    except AppError:
        await quota.refund_stt(quota_client, charged)
        raise
    if reservation["replayed"]:
        # The same operation was already admitted. Nothing new is reserved or submitted.
        await quota.refund_stt(quota_client, charged)
        return SpeechOutcome(status="manual_fallback", reason="replay_not_resubmitted")

    ledger = _Ledger(reservation["id"])
    if after_admission is not None:
        await after_admission()

    breaker = CircuitBreaker(quota_client, provider=PROVIDER, feature=Feature.STT.value)

    # 6. Breaker admission and the first durable attempt.
    try:
        await _require_lease(quota_client, lease)
        ledger.probe = await breaker.allow(current())
        attempt = await _authorise(
            sessionmaker,
            gate=gate,
            account=account,
            production=production,
            reservation_id=ledger.reservation_id,
            price_version_id=reservation["price_version_id"],
            fingerprint=audio_mac,
            now=current(),
        )
        ledger.attempt_id = attempt["attempt_id"]
    except AppError:
        await _release_refused(sessionmaker, ledger, breaker, current())
        await quota.refund_stt(quota_client, charged)
        raise

    if after_authorisation is not None:
        await after_authorisation()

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
        # A superseded owner never starts a retry. The reservation is released as unsent, and no
        # further wire request is made. The earlier attempt was already recorded as not sent.
        await _require_lease(quota_client, lease)
        ledger.probe = await breaker.allow(current())
        attempt_row = await _authorise(
            sessionmaker,
            gate=gate,
            account=account,
            production=production,
            reservation_id=ledger.reservation_id,
            price_version_id=reservation["price_version_id"],
            fingerprint=audio_mac,
            now=current(),
        )
        ledger.attempt_id = attempt_row["attempt_id"]

    # 7. Provider call. Outside every transaction. The quota charge stays: a submission was
    # authorised.
    try:
        result = await provider.transcribe(
            audio=audio,
            media_type=media_type,
            locale=locale,
            timeout_seconds=PROVIDER_TIMEOUT_SECONDS,
            before_attempt=before_attempt,
        )
    except AppError:
        await _release_refused(sessionmaker, ledger, breaker, current())
        raise
    except (NotSentError, ProviderFailureError) as exc:
        proven_unsent = isinstance(exc, NotSentError) or exc.proven_not_sent
        if proven_unsent and ledger.attempt_id is not None:
            async with UnitOfWork(sessionmaker) as uow:
                await budget.record_pre_send_failure(
                    uow.session, attempt_id=ledger.attempt_id, now=current()
                )
            ledger.attempt_id = None
            await _record_failure(breaker, ledger, current())
            async with UnitOfWork(sessionmaker) as uow:
                await budget.release_unauthorised(
                    uow.session,
                    reservation_id=ledger.reservation_id,
                    now=current(),
                    reason="not_sent_attempts_exhausted",
                )
            return SpeechOutcome(status="manual_fallback", reason="not_sent")
        # Any outcome that may have reached the provider keeps its exposure.
        await _record_failure(breaker, ledger, current())
        await _mark_unknown(sessionmaker, ledger, current())
        return SpeechOutcome(status="manual_fallback", reason="unknown_outcome")
    except asyncio.CancelledError:
        # Cancellation after submission may have reached the provider: never released. The
        # durable UNKNOWN mark runs first and is shielded, so a repeated cancellation cannot
        # skip it and leave the attempt in ``submitting`` forever.
        await _settle_cancelled(sessionmaker, breaker, ledger, current)
        raise
    except Exception:
        await _record_failure(breaker, ledger, current())
        await _mark_unknown(sessionmaker, ledger, current())
        return SpeechOutcome(status="manual_fallback", reason="unknown_outcome")

    # The provider answered. Its health is recorded before accounting.
    if ledger.probe is not None:
        await breaker.record(ledger.probe, success=True, now=current())
        ledger.probe = None

    # 8. Settlement. Reported billing is not returned by this adapter, so the cost is the
    # estimate from the validated, rounded-up duration under the admitted price version.
    # It is recorded as an estimate, never as provider-confirmed.
    settled_attempt = ledger.attempt_id
    if settled_attempt is None:
        raise AIUnavailableError(details={"reason": "attempt_missing"})
    try:
        async with UnitOfWork(sessionmaker) as uow:
            price = await repository.price_row(uow.session, reservation["price_version_id"])
            actual = stt_cost_micro_inr(price, billed_seconds=seconds)
            settled = await budget.record_success(
                uow.session, attempt_id=settled_attempt, actual_micro_inr=actual, now=current()
            )
    except asyncio.CancelledError:
        # Cancelled after a provider answer, before settlement committed. The attempt stays
        # exposed: it is marked UNKNOWN (shielded) unless the settlement already committed, in
        # which case the UNKNOWN mark is refused as a no-op. Either way the caller sees the cancel.
        await _settle_cancelled(sessionmaker, breaker, ledger, current)
        raise
    except Exception as exc:
        logger.error("ai_stt_settlement_failed", error_type=type(exc).__name__)
        await _mark_unknown(sessionmaker, ledger, current())
        return SpeechOutcome(status="manual_fallback", reason="accounting_failed")
    if settled["state"] != "committed":
        return SpeechOutcome(status="manual_fallback", reason="usage_over_reservation")
    # Settled above, before any language decision: the provider call was made and is billed
    # whether or not the employer accepts the transcript.
    requested = PROVIDER_LANGUAGE[locale]
    detected = result.language_code
    if detected is None:
        review_reason: str | None = "language_undetermined"
    elif detected != requested:
        review_reason = "language_mismatch"
    else:
        review_reason = None
    return SpeechOutcome(
        status="transcript",
        transcript=result.transcript,
        locale=locale.value,
        requested_language=requested,
        detected_language=detected,
        review_required=review_reason is not None,
        review_reason=review_reason,
    )


__all__ = ["PROVIDER_TIMEOUT_SECONDS", "SpeechOutcome", "SpeechProvider", "transcribe_speech"]
