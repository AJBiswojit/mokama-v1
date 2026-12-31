"""Job-parse assistance: converts sanitised free text into a draft the employer must confirm.

Contract (Prompt 19):
- An AI result is only a draft. This module never creates or publishes a job; only the
  confirmed ``POST /jobs`` path persists jobs.
- Every step that spends money runs in its own short transaction. The provider call happens
  between transactions, never inside an open one.
- Invalid model output is rejected with the manual fallback (AI_UNAVAILABLE); it is not repaired.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import Field

from app.core.errors import AppError
from app.core.uow import UnitOfWork
from app.db.models.enums import AIFeature
from app.modules.ai import budget, consent, quota, repository
from app.modules.ai.budget import AIUnavailableError, Bound
from app.modules.ai.gate import AIGate
from app.modules.ai.identity import intent_fingerprint, scoped_reservation_key
from app.modules.ai.outputs import StrictModel, parse_strict
from app.modules.ai.pricing import Feature, PriceVersion, llm_cost_micro_inr
from app.modules.ai.privacy import sanitize_for_model
from app.modules.ai.providers import LLMProvider, LLMResult, NotSentError

MAX_OUTPUT_TOKENS = 512
PROVIDER, MODEL = "sarvam", "sarvam-105b"
PROMPT_OVERHEAD_CHARS = 600


class JobDraft(StrictModel):
    """Structured draft shown to the employer for confirmation. Not persisted."""

    trade: str = Field(min_length=1, max_length=64)
    city: str = Field(min_length=1, max_length=64)
    headcount: int = Field(ge=1, le=50)
    hourly_rate_paise: int | None = Field(default=None, ge=0, le=1_000_000)


class ParseOutcome(StrictModel):
    status: str
    draft: JobDraft | None = None
    reason: str | None = None


def _fingerprint(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _prompt(text: str) -> str:
    return (
        "Extract a job draft as JSON with keys trade, city, headcount, hourly_rate_paise. "
        "Return JSON only.\n---\n" + text
    )


def _bound_for(prompt: str) -> Bound:
    # Conservative: one token is never assumed to be shorter than one character.
    return Bound(input_tokens=len(prompt), output_tokens=MAX_OUTPUT_TOKENS)


def _actual_cost(price: PriceVersion, result: LLMResult) -> int:
    u = result.usage
    return llm_cost_micro_inr(
        price,
        input_tokens=u.input_tokens,
        cached_input_tokens=u.cached_input_tokens,
        output_tokens=u.output_tokens,
    )


OrderingHook = Callable[[], Awaitable[None]]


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
    after_admission: OrderingHook | None = None,
    after_authorisation: OrderingHook | None = None,
) -> ParseOutcome:
    """Run one job-parse attempt. Returns a draft, or the manual fallback. Never persists.

    ``account`` is the authenticated caller. ``key`` is the client idempotency key; it is scoped
    to the
    account and feature before admission and is never stored raw.

    Refusals are raised, not returned, so the standard envelope carries them:
    ``AI_CONSENT_REQUIRED``
    (403), ``AI_CONSENT_VERSION_OUTDATED`` (409), ``AI_RATE_LIMITED`` (429) and ``AI_UNAVAILABLE``
    (503). Every refusal before submission releases what that step had created.

    Authorisation order (no external call inside an open transaction):

    1. Read-only consent pre-check, so a refusal never spends quota.
    2. Quota charge (shared Redis; atomic; idempotent per operation).
    3. Transaction 1: authoritative consent (account row ``FOR SHARE``) and monetary reservation.
    4. Transaction 2: authoritative submission authorisation (consent again, same lock) and attempt.
    5. Provider call, outside every transaction.
    6. Transaction 3: settlement from the admitted price version.

    ``after_admission`` and ``after_authorisation`` are ordering seams for the race tests.
    Production
    passes neither; each runs in the caller's task between the named commits.
    """
    gate.require(AIFeature.JOB_PARSE)
    if provider is None:
        # Fail closed: no adapter is configured, so no spend is possible and nothing is reserved.
        raise AIUnavailableError(details={"reason": "provider_not_configured"})
    if quota_client is None:
        raise AIUnavailableError(details={"reason": "quota_store_unavailable"})
    try:
        clean = sanitize_for_model(text)
    except AppError:
        return ParseOutcome(status="manual_fallback", reason="input_refused")
    prompt = _prompt(clean)
    if len(prompt) > PROMPT_OVERHEAD_CHARS + 4000:
        return ParseOutcome(status="manual_fallback", reason="input_too_long")

    reservation_key = scoped_reservation_key(
        account=account, feature=Feature.JOB_PARSE.value, client_key=key
    )
    intent = intent_fingerprint(
        feature=Feature.JOB_PARSE.value,
        provider=PROVIDER,
        model=MODEL,
        resource=None,  # a draft is not tied to a business resource until it is confirmed
        text=clean,
        params={"max_output_tokens": MAX_OUTPUT_TOKENS, "prompt": "job_parse_v1"},
    )

    # 1. Read-only consent pre-check: a refused caller never spends quota.
    await consent.require_state(
        sessionmaker, account, consent.PURPOSE_AI_PROCESSING, production=production
    )

    # 2. Individual quota. Keyed by the account, never by role or session. Replays are not re-
    # charged.
    op = quota.operation_digest(reservation_key)
    charged = await quota.charge(
        quota_client, policy=quota.JOB_PARSE_DAILY, account=account, op=op, now=now
    )

    # 3. Transaction 1: authoritative consent and monetary admission. Any refusal here releases the
    # quota charge; nothing was reserved or sent.
    try:
        async with UnitOfWork(sessionmaker) as uow:
            await consent.require_granted(
                uow.session, account, consent.PURPOSE_AI_PROCESSING, production=production
            )
            reservation = await budget.reserve(
                uow.session,
                key=reservation_key,
                feature=Feature.JOB_PARSE,
                provider=PROVIDER,
                model=MODEL,
                bound=_bound_for(prompt),
                max_attempts=1,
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

    if after_admission is not None:
        await after_admission()

    # 4. Transaction 2: authoritative submission authorisation. A withdrawal committed before this
    # point wins; the reservation is released with no provider call.
    try:
        async with UnitOfWork(sessionmaker) as uow:
            await consent.require_granted(
                uow.session, account, consent.PURPOSE_AI_PROCESSING, production=production
            )
            attempt = await budget.begin_attempt(
                uow.session,
                reservation_id=reservation["id"],
                fingerprint=_fingerprint(prompt),
                now=now,
            )
    except AppError:
        async with UnitOfWork(sessionmaker) as uow:
            await budget.release_unauthorised(
                uow.session, reservation_id=reservation["id"], now=now
            )
        await quota.refund(quota_client, charged)
        raise

    if after_authorisation is not None:
        await after_authorisation()

    # 5. Provider call. Outside every transaction. The quota charge stays: a submission was
    # authorised.
    try:
        result = provider.complete(prompt=prompt, max_output_tokens=MAX_OUTPUT_TOKENS)
    except NotSentError:
        async with UnitOfWork(sessionmaker) as uow:
            await budget.record_pre_send_failure(
                uow.session, attempt_id=attempt["attempt_id"], now=now
            )
        return ParseOutcome(status="manual_fallback", reason="not_sent")
    except Exception:
        async with UnitOfWork(sessionmaker) as uow:
            await budget.record_unknown(uow.session, attempt_id=attempt["attempt_id"], now=now)
        return ParseOutcome(status="manual_fallback", reason="unknown_outcome")

    # 6. Settlement: commit the actual cost from the admitted price version.
    async with UnitOfWork(sessionmaker) as uow:
        price = await repository.price_row(uow.session, reservation["price_version_id"])
        actual = _actual_cost(price, result)
        settled = await budget.record_success(
            uow.session,
            attempt_id=attempt["attempt_id"],
            actual_micro_inr=actual,
            now=now,
        )
    if settled["state"] != "committed":
        return ParseOutcome(status="manual_fallback", reason="usage_over_reservation")
    try:
        draft = parse_strict(JobDraft, result.text)
    except AppError:
        return ParseOutcome(status="manual_fallback", reason="invalid_output")
    return ParseOutcome(status="draft", draft=draft)
