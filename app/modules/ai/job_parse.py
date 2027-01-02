"""Job-parse assistance: converts sanitised free text into a draft the employer must confirm.

Contract (Prompt 19):
- An AI result is only a draft. This module never creates or publishes a job; only the
  confirmed ``POST /jobs`` path persists jobs.
- Every step that spends money runs in its own short transaction. The provider call happens
  between transactions, never inside an open one.
- Invalid model output is rejected with the manual fallback (AI_UNAVAILABLE); it is not repaired.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.core.errors import AppError
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.db.models.enums import AIFeature
from app.modules.ai import budget, consent, quota, repository
from app.modules.ai.budget import AIUnavailableError, Bound
from app.modules.ai.circuit import CircuitBreaker, Probe
from app.modules.ai.gate import AIGate
from app.modules.ai.identity import intent_fingerprint, scoped_reservation_key
from app.modules.ai.outputs import parse_strict
from app.modules.ai.pricing import IST, Feature, PriceVersion, llm_cost_micro_inr
from app.modules.ai.privacy import sanitize_for_model
from app.modules.ai.providers import LLMProvider, LLMRequest, LLMResult, NotSentError
from app.modules.ai.reference_resolution import (
    ReferenceResolution,
    RefStatus,
    resolve_references,
)
from app.modules.ai.sarvam.admission import assert_expenditure_allowed
from app.modules.ai.sarvam.failures import ProviderFailureError
from app.modules.ai.voice_draft import Extraction, Status, VoiceDraft, build_draft
from app.modules.reference.settings_service import SettingsConfigurationError, SettingsService

logger = get_logger(__name__)

MAX_OUTPUT_TOKENS = 512
WAGE_SANITY_KEY = "WAGE_SANITY_MAX_PAISE_PER_DAY"
PROVIDER, MODEL = "sarvam", "sarvam-105b"
PROMPT_OVERHEAD_CHARS = 600
#: Total time allowed for one logical provider request, across its proven-unsent retries.
PROVIDER_TIMEOUT_SECONDS = 45.0


class ParseOutcome(BaseModel):
    """What the endpoint may return. ``draft`` is a validated suggestion, never a JobCreate.

    ``references`` holds authoritative catalogue matches only. Nothing here is persisted.
    """

    model_config = ConfigDict(extra="forbid")

    status: str
    draft: VoiceDraft | None = None
    references: ReferenceResolution | None = None
    reason: str | None = None


def _fingerprint(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _prompt(text: str) -> str:
    """Deterministic identity of the sanitised input. The provider owns the wire instruction."""
    return "Extract a job draft as JSON (job_parse_v2 schema). Return JSON only.\n---\n" + text


def _actual_cost(price: PriceVersion, result: LLMResult) -> int:
    u = result.usage
    return llm_cost_micro_inr(
        price,
        input_tokens=u.input_tokens,
        cached_input_tokens=u.cached_input_tokens,
        output_tokens=u.output_tokens,
    )


OrderingHook = Callable[[], Awaitable[None]]


class _Ledger:
    """The attempt in flight. Each outcome is recorded exactly once, then the ledger is cleared."""

    def __init__(self, reservation_id: uuid.UUID) -> None:
        self.reservation_id = reservation_id
        self.attempt_id: uuid.UUID | None = None
        self.probe: Probe | None = None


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
    voice_origin: bool = False,
) -> dict[str, Any]:
    """Transaction: consent, kill switch, price admissibility and a durable attempt, one commit."""
    async with UnitOfWork(sessionmaker) as uow:
        await consent.require_granted(
            uow.session, account, consent.PURPOSE_AI_PROCESSING, production=production
        )
        if voice_origin:
            await consent.require_granted(
                uow.session, account, consent.PURPOSE_VOICE_PROCESSING, production=production
            )
        price = await repository.price_row(uow.session, price_version_id)
        assert_expenditure_allowed(gate, AIFeature.JOB_PARSE, price, now=now)
        return await budget.begin_attempt(
            uow.session, reservation_id=reservation_id, fingerprint=fingerprint, now=now
        )


async def _release_refused(
    sessionmaker: Any, ledger: _Ledger, breaker: CircuitBreaker, now: dt.datetime
) -> None:
    """Release everything an authorisation refusal left behind. No provider call was made."""
    if ledger.probe is not None:
        await breaker.abandon(ledger.probe, now=now)
        ledger.probe = None
    async with UnitOfWork(sessionmaker) as uow:
        await budget.release_unauthorised(
            uow.session, reservation_id=ledger.reservation_id, now=now
        )


async def _mark_unknown(sessionmaker: Any, ledger: _Ledger, now: dt.datetime) -> None:
    """Keep the reservation protected. Used when the outcome may have reached the provider."""
    if ledger.attempt_id is None:
        return
    try:
        async with UnitOfWork(sessionmaker) as uow:
            await budget.record_unknown(uow.session, attempt_id=ledger.attempt_id, now=now)
    except Exception as exc:  # the stale-attempt sweep is the backstop
        logger.error("ai_unknown_mark_failed", error_type=type(exc).__name__)
    finally:
        ledger.attempt_id = None


async def parse_job_text(
    sessionmaker: Any,
    *,
    gate: AIGate,
    provider: LLMProvider | None,
    account: uuid.UUID,
    text: str,
    key: str,
    now: dt.datetime,
    production: bool = False,
    quota_client: Any | None = None,
    clock: Callable[[], dt.datetime] | None = None,
    after_admission: OrderingHook | None = None,
    after_authorisation: OrderingHook | None = None,
    voice_origin: bool = False,
) -> ParseOutcome:
    """Run one job-parse request. Returns a draft or the manual fallback. Never persists a job.

    ``account`` is the authenticated caller. ``key`` is the client idempotency key, scoped to the
    account and feature before admission and never stored raw.

    Refusals are raised so the standard envelope carries them: ``AI_CONSENT_REQUIRED`` (403),
    ``AI_CONSENT_VERSION_OUTDATED`` (409), ``AI_RATE_LIMITED`` (429) and ``AI_UNAVAILABLE`` (503).
    Every refusal before submission releases what that step had created.

    Order (no external call inside an open transaction):

    1. Read-only consent pre-check, so a refusal never spends quota.
    2. Quota charge (shared Redis; atomic; idempotent per operation).
    3. Transaction 1: consent and monetary reservation for ``provider.max_attempts`` attempts.
    4. Shared circuit-breaker admission. A refusal releases the reservation.
    5. Transaction 2: consent, price admissibility and the durable attempt.
    6. Provider call, outside every transaction. Proven-unsent retries re-run step 4 and 5 through
       ``before_attempt``. Nothing else is retried.
    7. Settlement, or UNKNOWN for any outcome that may have reached the provider.

    ``clock`` supplies the time for each later step (defaults to ``now``). ``after_admission`` and
    ``after_authorisation`` are ordering seams for the race tests.
    """
    gate.require(AIFeature.JOB_PARSE)
    if provider is None:
        # Fail closed: no adapter is configured, so no spend is possible and nothing is reserved.
        raise AIUnavailableError(details={"reason": "provider_not_configured"})
    if quota_client is None:
        raise AIUnavailableError(details={"reason": "quota_store_unavailable"})
    # The wage ceiling is read before any quota or reservation. A missing or invalid operator
    # setting fails closed here, so nothing is spent and the client keeps the manual form.
    try:
        wage_sanity = int(await SettingsService(sessionmaker).get(WAGE_SANITY_KEY))
    except SettingsConfigurationError as exc:
        raise AIUnavailableError(details={"reason": "settings_unavailable"}) from exc
    current: Callable[[], dt.datetime] = clock if clock is not None else (lambda: now)
    try:
        clean = sanitize_for_model(text)
    except AppError:
        return ParseOutcome(status="manual_fallback", reason="input_refused")
    prompt = _prompt(clean)
    if len(prompt) > PROMPT_OVERHEAD_CHARS + 4000:
        return ParseOutcome(status="manual_fallback", reason="input_too_long")

    # One reference instant per logical parse, preserved across every retry of that parse.
    reference_date = now.astimezone(IST).date()
    reservation_key = scoped_reservation_key(
        account=account, feature=Feature.JOB_PARSE.value, client_key=key
    )
    intent = intent_fingerprint(
        feature=Feature.JOB_PARSE.value,
        provider=PROVIDER,
        model=MODEL,
        resource=None,  # a draft is not tied to a business resource until it is confirmed
        text=clean,
        params={"max_output_tokens": MAX_OUTPUT_TOKENS, "prompt": "job_parse_v2"},
    )

    # 1. Read-only consent pre-check: a refused caller never spends quota.
    await consent.require_state(
        sessionmaker, account, consent.PURPOSE_AI_PROCESSING, production=production
    )
    if voice_origin:
        await consent.require_state(
            sessionmaker, account, consent.PURPOSE_VOICE_PROCESSING, production=production
        )

    # 2. Individual quota. Keyed by the account, never by role or session. Replays are not re-
    # charged.
    op = quota.operation_digest(reservation_key)
    charged = await quota.charge(
        quota_client, policy=quota.JOB_PARSE_DAILY, account=account, op=op, now=now
    )

    # 3. Transaction 1: consent and monetary admission for every attempt the provider may make.
    bound = Bound(
        input_tokens=len(prompt) + provider.input_overhead_chars,
        output_tokens=MAX_OUTPUT_TOKENS,
    )
    try:
        async with UnitOfWork(sessionmaker) as uow:
            await consent.require_granted(
                uow.session, account, consent.PURPOSE_AI_PROCESSING, production=production
            )
            if voice_origin:
                await consent.require_granted(
                    uow.session, account, consent.PURPOSE_VOICE_PROCESSING, production=production
                )
            reservation = await budget.reserve(
                uow.session,
                key=reservation_key,
                feature=Feature.JOB_PARSE,
                provider=PROVIDER,
                model=MODEL,
                bound=bound,
                max_attempts=provider.max_attempts,
                now=now,
                enabled=True,
                intent=intent,
            )
    except AppError:
        await quota.refund(quota_client, charged)
        raise
    if reservation["replayed"]:
        # The same operation was already admitted: no second reservation, no submission.
        await quota.refund(quota_client, charged)
        return ParseOutcome(status="manual_fallback", reason="replay_not_resubmitted")

    ledger = _Ledger(reservation["id"])
    fingerprint = _fingerprint(prompt)
    if after_admission is not None:
        await after_admission()

    breaker = CircuitBreaker(quota_client, provider=PROVIDER, feature=Feature.JOB_PARSE.value)

    # 4 and 5 for the first attempt. A refusal here releases the reservation and the probe lease.
    try:
        ledger.probe = await breaker.allow(current())
        attempt = await _authorise(
            sessionmaker,
            gate=gate,
            account=account,
            production=production,
            reservation_id=ledger.reservation_id,
            price_version_id=reservation["price_version_id"],
            fingerprint=fingerprint,
            now=current(),
            voice_origin=voice_origin,
        )
        ledger.attempt_id = attempt["attempt_id"]
    except AppError:
        await _release_refused(sessionmaker, ledger, breaker, current())
        # The quota charge stays only once submission is authorised. This refusal is before that.
        await quota.refund(quota_client, charged)
        raise

    if after_authorisation is not None:
        await after_authorisation()

    async def before_attempt(attempt_no: int) -> None:
        """Runs before every wire attempt after the first (the only retries are proven-unsent)."""
        if attempt_no == 1:
            return
        previous = ledger.attempt_id
        if previous is not None:
            # The previous attempt was proven unsent and the transport will retry. Record it, which
            # returns the reservation to ``reserved`` while attempts remain.
            async with UnitOfWork(sessionmaker) as uow:
                await budget.record_pre_send_failure(
                    uow.session, attempt_id=previous, now=current()
                )
            ledger.attempt_id = None
        if ledger.probe is not None:
            await breaker.record(ledger.probe, success=False, now=current())
            ledger.probe = None
        ledger.probe = await breaker.allow(current())
        attempt_row = await _authorise(
            sessionmaker,
            gate=gate,
            account=account,
            production=production,
            reservation_id=ledger.reservation_id,
            price_version_id=reservation["price_version_id"],
            fingerprint=fingerprint,
            now=current(),
            voice_origin=voice_origin,
        )
        ledger.attempt_id = attempt_row["attempt_id"]

    # 6. Provider call. Outside every transaction. The quota charge stays: a submission was
    # authorised.
    request = LLMRequest(
        feature=Feature.JOB_PARSE.value,
        user_text=f"Reference date (Asia/Kolkata): {reference_date.isoformat()}\n---\n{clean}",
        max_output_tokens=MAX_OUTPUT_TOKENS,
        timeout_seconds=PROVIDER_TIMEOUT_SECONDS,
    )
    try:
        result = await provider.complete(request, before_attempt=before_attempt)
    except AppError:
        # An authorisation refusal between attempts. The proven-unsent attempt was recorded already.
        await _release_refused(sessionmaker, ledger, breaker, current())
        raise
    except (NotSentError, ProviderFailureError) as exc:
        proven_unsent = isinstance(exc, NotSentError) or exc.proven_not_sent
        if proven_unsent and ledger.attempt_id is not None:
            # Final proven-unsent failure: release only the remaining applicable exposure.
            async with UnitOfWork(sessionmaker) as uow:
                await budget.record_pre_send_failure(
                    uow.session, attempt_id=ledger.attempt_id, now=current()
                )
            ledger.attempt_id = None
            await _release_after_unsent(sessionmaker, ledger, breaker, current())
            return ParseOutcome(status="manual_fallback", reason="not_sent")
        await _record_failure(breaker, ledger, current())
        await _mark_unknown(sessionmaker, ledger, current())
        return ParseOutcome(status="manual_fallback", reason="unknown_outcome")
    except asyncio.CancelledError:
        # Cancellation after submission may have reached the provider: never released.
        await _record_failure(breaker, ledger, current())
        await _mark_unknown(sessionmaker, ledger, current())
        raise
    except Exception:
        await _record_failure(breaker, ledger, current())
        await _mark_unknown(sessionmaker, ledger, current())
        return ParseOutcome(status="manual_fallback", reason="unknown_outcome")

    # The provider responded. Its health is recorded before accounting, so a local write failure
    # cannot be mistaken for a provider failure.
    if ledger.probe is not None:
        await breaker.record(ledger.probe, success=True, now=current())
        ledger.probe = None

    # 7. Settlement from the admitted price version. A failed write leaves the attempt UNKNOWN.
    settled_attempt = ledger.attempt_id
    if settled_attempt is None:
        # Unreachable by construction: every successful call has a recorded attempt. Refuse loudly.
        raise AIUnavailableError(details={"reason": "attempt_missing"})
    try:
        async with UnitOfWork(sessionmaker) as uow:
            price = await repository.price_row(uow.session, reservation["price_version_id"])
            actual = _actual_cost(price, result)
            settled = await budget.record_success(
                uow.session,
                attempt_id=settled_attempt,
                actual_micro_inr=actual,
                now=current(),
            )
    except Exception as exc:
        logger.error("ai_settlement_failed", error_type=type(exc).__name__)
        await _mark_unknown(sessionmaker, ledger, current())
        return ParseOutcome(status="manual_fallback", reason="accounting_failed")
    if settled["state"] != "committed":
        return ParseOutcome(status="manual_fallback", reason="usage_over_reservation")
    try:
        extraction = parse_strict(Extraction, result.text)
    except AppError:
        # The response was billed. Its spend stays committed; only the invalid output is refused.
        return ParseOutcome(status="manual_fallback", reason="invalid_output")
    draft = build_draft(extraction, now=now, wage_sanity_paise=wage_sanity)
    if draft.status is Status.INVALID:
        return ParseOutcome(status="manual_fallback", reason="invalid_output")
    try:
        async with UnitOfWork(sessionmaker) as uow:
            references = await resolve_references(
                uow.session, trade_text=extraction.trade_text, location=extraction.location_text
            )
    except Exception as exc:
        logger.error("ai_reference_resolution_failed", error_type=type(exc).__name__)
        return ParseOutcome(status="manual_fallback", reason="reference_unavailable")
    draft = _gate_on_references(draft, references)
    return ParseOutcome(status="draft", draft=draft, references=references)


def _gate_on_references(draft: VoiceDraft, references: ReferenceResolution) -> VoiceDraft:
    """A draft is complete only when every reference ``JobCreate`` needs is exact or implied.

    Trade, state, district and block are all required IDs. Any other resolution (missing, unknown,
    ambiguous, inactive, unsupported, contradictory) leaves the draft for employer review. No
    identifier is filled in and nothing is fabricated.
    """
    required = (references.trade, references.state, references.district, references.block)
    resolved = all(item.status in (RefStatus.EXACT, RefStatus.IMPLIED) for item in required)
    if resolved or draft.status is not Status.DRAFT:
        return draft
    return draft.model_copy(update={"status": Status.REVIEW_REQUIRED})


async def _record_failure(breaker: CircuitBreaker, ledger: _Ledger, now: dt.datetime) -> None:
    if ledger.probe is not None:
        await breaker.record(ledger.probe, success=False, now=now)
        ledger.probe = None


async def _release_after_unsent(
    sessionmaker: Any, ledger: _Ledger, breaker: CircuitBreaker, now: dt.datetime
) -> None:
    await _record_failure(breaker, ledger, now)
    async with UnitOfWork(sessionmaker) as uow:
        await budget.release_unauthorised(
            uow.session,
            reservation_id=ledger.reservation_id,
            now=now,
            reason="not_sent_attempts_exhausted",
        )
