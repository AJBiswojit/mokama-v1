"""Database-authoritative AI budget admission, attempts and UNKNOWN retention (Prompt 19).

Rules enforced here and by the database:

- Admission locks the monthly counters (IST period), selects exactly one admissible verified
  price version at ``now`` (fail closed on none or ambiguity), and reserves the worst-case cost
  for ``max_attempts`` pre-send attempts before anything is submitted.
- ``committed + reserved <= limit`` for the global scope and for the feature scope. A CHECK on
  the counters refuses any write that would break this, so concurrent admissions cannot overspend.
- A durable attempt row is committed before any provider call, and at most one attempt per
  reservation may be in flight (partial unique index).
- Only a failure proven to occur before the request was sent releases money. Anything else
  moves the reservation to UNKNOWN, where the reserved amount stays held until an authorized
  reconciliation decides it.
- Settled amounts are never re-priced: a reservation keeps the price version and IST period it
  was admitted under.

Callers must commit the surrounding unit of work before any provider call. This module never
calls a provider and never opens a transaction of its own.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from dataclasses import dataclass
from typing import Any

from app.core.errors import AppError, Conflict, ValidationFailed
from app.core.uow import TransactionSession
from app.db.models.ai import AIAttempt, AIReservation
from app.modules.ai import repository as repo
from app.modules.ai.pricing import (
    FEATURE_BUDGET_MICRO_INR,
    MONTHLY_BUDGET_MICRO_INR,
    BillingUnit,
    Feature,
    PriceVersion,
    PricingError,
    ist_month_key,
    llm_cost_micro_inr,
    select_admissible,
    stt_cost_micro_inr,
    tts_cost_micro_inr,
)

MAX_ATTEMPTS_LIMIT = 5
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
GLOBAL = "global"
assert sum(FEATURE_BUDGET_MICRO_INR.values()) == MONTHLY_BUDGET_MICRO_INR


class AIUnavailableError(AppError):
    """AI cannot run for this request. The caller must use the manual fallback.

    The user-facing message is owner-approved interface copy (localized under ``ai.unavailable``).
    The internal reason (kill switch, budget, price, counters) stays in ``details`` for server-side
    logs and tests, and is never placed in the HTTP envelope: budget internals and provider state
    are not user-facing.
    """

    code = "AI_UNAVAILABLE"
    http_status = 503
    message_code = "ai.unavailable"
    default_message = "AI assistance is currently unavailable. Please try again later."

    def to_envelope(self, *, request_id: str | None = None) -> dict[str, Any]:
        envelope = super().to_envelope(request_id=request_id)
        envelope["error"]["details"] = {}
        return envelope


@dataclass(frozen=True, slots=True)
class Bound:
    """Worst-case billable usage for one attempt, in the unit the feature is billed in."""

    seconds: int = 0
    characters: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


def bound_cost_micro_inr(version: PriceVersion, bound: Bound) -> int:
    """Worst-case cost of one attempt under ``version``.

    Cached input is priced at the full input rate here, which is never cheaper than a real
    cached response, so the bound stays conservative without assuming a cache discount.
    """
    if version.billing_unit is BillingUnit.PER_MINUTE:
        return stt_cost_micro_inr(version, billed_seconds=bound.seconds)
    if version.billing_unit is BillingUnit.PER_THOUSAND_CHARS:
        return tts_cost_micro_inr(version, characters=bound.characters)
    return llm_cost_micro_inr(
        version,
        input_tokens=bound.input_tokens,
        cached_input_tokens=0,
        output_tokens=bound.output_tokens,
    )


def _refuse(reason: str, **extra: Any) -> AIUnavailableError:
    return AIUnavailableError(details={"reason": reason, **extra})


def _check_now(now: dt.datetime) -> None:
    if now.tzinfo is None:
        raise ValidationFailed(details={"errors": [{"field": "now", "reason": "must_be_aware"}]})


def _scopes(feature: Feature) -> list[str]:
    return [GLOBAL, feature.value]


def _limits(feature: Feature) -> dict[str, int]:
    return {GLOBAL: MONTHLY_BUDGET_MICRO_INR, feature.value: FEATURE_BUDGET_MICRO_INR[feature]}


async def reserve(
    session: TransactionSession,
    *,
    key: str,
    feature: Feature,
    provider: str,
    model: str,
    bound: Bound,
    max_attempts: int,
    now: dt.datetime,
    enabled: bool,
    intent: str,
) -> dict[str, Any]:
    """Admit a request: one reservation covering ``max_attempts`` worst-case attempts.

    ``intent`` is the privacy-safe fingerprint of the normalised request (SHA-256 hex). It is
    stored with the reservation, so a key replayed for a *different* request is refused even when
    the feature, provider, model, attempt count and worst-case bound are identical.

    Idempotent on ``key``: a replay with the identical intent returns the existing reservation and
    reserves nothing new. Raises ``AIUnavailableError`` (fail closed) when AI is disabled, the
    price is missing, expired or ambiguous, or the budget cannot cover the reservation.
    """
    _check_now(now)
    if not key or len(key) > 200:
        raise ValidationFailed(details={"errors": [{"field": "key", "reason": "invalid"}]})
    if not _HEX64.match(intent):
        raise ValidationFailed(details={"errors": [{"field": "intent", "reason": "sha256"}]})
    if not 1 <= max_attempts <= MAX_ATTEMPTS_LIMIT:
        raise ValidationFailed(details={"errors": [{"field": "max_attempts", "reason": "range"}]})
    if not enabled:
        raise _refuse("ai_disabled")

    period = ist_month_key(now)
    scopes = _scopes(feature)
    # An authoritative charge above a reservation is an unresolved overspend. Until an authorized
    # review resolves it, no new exposure is admitted (Prompt 19 §2, owner-approved).
    if await repo.open_discrepancy_count(session) > 0:
        raise _refuse("open_discrepancy")
    await repo.ensure_counters(session, period, _limits(feature))
    counters = await repo.lock_counters(session, period, scopes)
    if set(counters) != set(scopes):
        raise _refuse("counters_unavailable")

    existing = await repo.reservation_by_key(session, key)
    if existing is not None:
        if (
            existing.feature != feature.value
            or existing.max_attempts != max_attempts
            or existing.period_key != period
            or existing.intent_fingerprint != intent
        ):
            raise Conflict(details={"reason": "reservation_key_reused"})
        await _assert_same_intent(session, existing, provider, model, bound)
        return _view(existing, replayed=True)

    try:
        versions = await repo.price_versions_for(
            session, provider=provider, model=model, feature=feature.value
        )
        price = select_admissible(versions, provider=provider, model=model, feature=feature, at=now)
        per_attempt = bound_cost_micro_inr(price, bound)
    except PricingError as exc:
        raise _refuse("price_unavailable", pricing=type(exc).__name__) from exc
    if per_attempt <= 0:
        raise _refuse("zero_bound_not_admissible")
    amount = per_attempt * max_attempts

    for scope in scopes:
        row = counters[scope]
        # Overrun is real economic exposure beyond capacity, so it also consumes capacity here.
        used = row.committed_micro_inr + row.reserved_micro_inr + row.overrun_micro_inr
        if used + amount > row.limit_micro_inr:
            raise _refuse("budget_exhausted", scope=scope)

    price_row_id = uuid.UUID(price.version_id)
    reservation = AIReservation(
        reservation_key=key,
        period_key=period,
        feature=feature.value,
        price_version_id=price_row_id,
        max_attempts=max_attempts,
        reserved_micro_inr=amount,
        intent_fingerprint=intent,
        state="reserved",
        created_at=now,
        updated_at=now,
    )
    session.raw.add(reservation)
    await session.flush()
    await repo.adjust_counters(session, period, scopes, reserved=amount, now=now)
    return _view(reservation, replayed=False)


async def _assert_same_intent(
    session: TransactionSession,
    existing: AIReservation,
    provider: str,
    model: str,
    bound: Bound,
) -> None:
    """A replayed key must describe the same request, not merely the same feature.

    The stored price version is the one admitted, so recomputing the bound under it reproduces
    the original reservation exactly without a schema change. Anything else is a conflicting
    intent and is refused rather than silently returning the older reservation.
    """
    price = await repo.price_row(session, existing.price_version_id)
    if price.provider != provider or price.model != model:
        raise Conflict(details={"reason": "reservation_key_reused"})
    try:
        per_attempt = bound_cost_micro_inr(price, bound)
    except PricingError as exc:
        raise Conflict(details={"reason": "reservation_key_reused"}) from exc
    if per_attempt * existing.max_attempts != existing.reserved_micro_inr:
        raise Conflict(details={"reason": "reservation_key_reused"})


async def begin_attempt(
    session: TransactionSession,
    *,
    reservation_id: uuid.UUID,
    fingerprint: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Record a durable attempt identity. Commit the unit of work before the provider call."""
    _check_now(now)
    if not _HEX64.match(fingerprint):
        raise ValidationFailed(details={"errors": [{"field": "fingerprint", "reason": "sha256"}]})
    reservation = await repo.reservation_for_update(session, reservation_id)
    if reservation.state != "reserved":
        raise _refuse("reservation_not_submittable", state=reservation.state)
    attempts = await repo.attempts_for(session, reservation_id)
    if len(attempts) >= reservation.max_attempts:
        raise _refuse("attempts_exhausted")
    attempt = AIAttempt(
        reservation_id=reservation_id,
        attempt_no=len(attempts) + 1,
        state="submitting",
        request_fingerprint=fingerprint,
        created_at=now,
    )
    session.raw.add(attempt)
    reservation.state = "submitting"
    reservation.updated_at = now
    await session.flush()  # the partial unique index enforces a single in-flight attempt
    return {"attempt_id": attempt.id, "attempt_no": attempt.attempt_no}


async def _attempt_and_reservation(
    session: TransactionSession, attempt_id: uuid.UUID
) -> tuple[AIAttempt, AIReservation]:
    attempt = await session.raw.get_one(AIAttempt, attempt_id)
    reservation = await repo.reservation_for_update(session, attempt.reservation_id)
    return attempt, reservation


async def record_success(
    session: TransactionSession, *, attempt_id: uuid.UUID, actual_micro_inr: int, now: dt.datetime
) -> dict[str, Any]:
    """Commit the actual cost computed from the admitted price and reported usage."""
    _check_now(now)
    attempt, reservation = await _attempt_and_reservation(session, attempt_id)
    if attempt.state != "submitting" or reservation.state != "submitting":
        raise Conflict(details={"reason": "attempt_not_in_flight"})
    if actual_micro_inr < 0 or actual_micro_inr > reservation.reserved_micro_inr:
        # Usage above the reservation is never absorbed silently. It stays UNKNOWN for review.
        # Returned rather than raised: a raise would roll back the UNKNOWN marking itself.
        await _mark_unknown(session, attempt, reservation, now)
        return {"reservation_id": reservation.id, "state": "unknown", "reason": "usage_over"}
    amount = reservation.reserved_micro_inr
    await repo.adjust_counters(
        session,
        reservation.period_key,
        [GLOBAL, reservation.feature],
        reserved=-amount,
        committed=actual_micro_inr,
        now=now,
    )
    attempt.state = "succeeded"
    attempt.finished_at = now
    reservation.state = "committed"
    reservation.actual_micro_inr = actual_micro_inr
    reservation.authoritative_micro_inr = actual_micro_inr
    reservation.decided_at = now
    reservation.updated_at = now
    await session.flush()
    return {"reservation_id": reservation.id, "state": "committed", "actual": actual_micro_inr}


async def record_pre_send_failure(
    session: TransactionSession, *, attempt_id: uuid.UUID, now: dt.datetime
) -> dict[str, Any]:
    """Only a failure proven to occur before sending may release capacity."""
    _check_now(now)
    attempt, reservation = await _attempt_and_reservation(session, attempt_id)
    if attempt.state != "submitting" or reservation.state != "submitting":
        raise Conflict(details={"reason": "attempt_not_in_flight"})
    attempt.state = "failed_before_send"
    attempt.finished_at = now
    reservation.updated_at = now
    exhausted = attempt.attempt_no >= reservation.max_attempts
    if exhausted:
        await repo.adjust_counters(
            session,
            reservation.period_key,
            [GLOBAL, reservation.feature],
            reserved=-reservation.reserved_micro_inr,
            now=now,
        )
        reservation.state = "released"
        reservation.release_reason = "attempts_exhausted_before_send"
        reservation.decided_at = now
    else:
        reservation.state = "reserved"  # still held for the remaining attempts
    await session.flush()
    return {"reservation_id": reservation.id, "state": reservation.state}


async def _mark_unknown(
    session: TransactionSession,
    attempt: AIAttempt,
    reservation: AIReservation,
    now: dt.datetime,
) -> None:
    attempt.state = "unknown"
    attempt.finished_at = now
    reservation.state = "unknown"
    reservation.updated_at = now
    await repo.adjust_counters(
        session,
        reservation.period_key,
        [GLOBAL, reservation.feature],
        unknown=reservation.reserved_micro_inr,
        now=now,
    )
    await session.flush()


async def record_unknown(
    session: TransactionSession, *, attempt_id: uuid.UUID, now: dt.datetime
) -> dict[str, Any]:
    """Any outcome that might have reached the provider keeps its reserved capacity."""
    _check_now(now)
    attempt, reservation = await _attempt_and_reservation(session, attempt_id)
    if attempt.state != "submitting":
        raise Conflict(details={"reason": "attempt_not_in_flight"})
    await _mark_unknown(session, attempt, reservation, now)
    return {"reservation_id": reservation.id, "state": "unknown"}


async def release_stale_pre_submission(
    session: TransactionSession,
    *,
    reservation_id: uuid.UUID,
    now: dt.datetime,
    ttl: dt.timedelta,
) -> dict[str, Any]:
    """Release a reservation that never reached submission and has been idle past ``ttl``.

    Safe because a reservation in ``reserved`` state has no in-flight attempt, so no request
    can have left the system for it.
    """
    _check_now(now)
    reservation = await repo.reservation_for_update(session, reservation_id)
    if reservation.state != "reserved":
        raise Conflict(details={"reason": "not_stale_candidate", "state": reservation.state})
    if reservation.updated_at + ttl > now:
        raise Conflict(details={"reason": "not_yet_stale"})
    await repo.adjust_counters(
        session,
        reservation.period_key,
        [GLOBAL, reservation.feature],
        reserved=-reservation.reserved_micro_inr,
        now=now,
    )
    reservation.state = "released"
    reservation.release_reason = "stale_pre_submission"
    reservation.decided_at = now
    reservation.updated_at = now
    await session.flush()
    return {"reservation_id": reservation.id, "state": "released"}


async def release_unauthorised(
    session: TransactionSession,
    *,
    reservation_id: uuid.UUID,
    now: dt.datetime,
    reason: str = "consent_withdrawn_before_submission",
) -> dict[str, Any]:
    """Release a reservation whose remaining exposure can no longer be used.

    Releasable: a ``reserved`` reservation whose attempts (if any) all ended ``failed_before_send``.
    Those attempts were proven unsent, so no request can be in flight for this reservation. A
    reservation with an in-flight, succeeded or UNKNOWN attempt is never released. Counters are
    adjusted exactly once, in the same transaction as the state change.
    """
    _check_now(now)
    reservation = await repo.reservation_for_update(session, reservation_id)
    if reservation.state != "reserved":
        return {"reservation_id": reservation.id, "state": reservation.state, "released": False}
    attempts = await repo.attempts_for(session, reservation_id)
    if any(attempt.state != "failed_before_send" for attempt in attempts):
        return {"reservation_id": reservation.id, "state": reservation.state, "released": False}
    await repo.adjust_counters(
        session,
        reservation.period_key,
        [GLOBAL, reservation.feature],
        reserved=-reservation.reserved_micro_inr,
        now=now,
    )
    reservation.state = "released"
    reservation.release_reason = reason
    reservation.decided_at = now
    reservation.updated_at = now
    await session.flush()
    return {"reservation_id": reservation.id, "state": "released", "released": True}


async def expire_inflight_attempt(
    session: TransactionSession,
    *,
    attempt_id: uuid.UUID,
    now: dt.datetime,
    ttl: dt.timedelta,
) -> dict[str, Any]:
    """A submission that never reported back cannot be proven unsent: it becomes UNKNOWN."""
    _check_now(now)
    attempt, reservation = await _attempt_and_reservation(session, attempt_id)
    if attempt.state != "submitting":
        raise Conflict(details={"reason": "attempt_not_in_flight"})
    if attempt.created_at + ttl > now:
        raise Conflict(details={"reason": "not_yet_expired"})
    await _mark_unknown(session, attempt, reservation, now)
    return {"reservation_id": reservation.id, "state": "unknown"}


async def reconcile_unknown(
    session: TransactionSession,
    *,
    reservation_id: uuid.UUID,
    decision: str,
    actual_micro_inr: int | None,
    now: dt.datetime,
) -> dict[str, Any]:
    """Authorized reconciliation of an UNKNOWN reservation (internal; no route is exposed).

    ``committed`` needs provider billing evidence as ``actual_micro_inr``. ``released`` is only
    valid when the provider has evidenced that nothing was billed. The caller is responsible
    for the authorization and audit of this decision.
    """
    _check_now(now)
    reservation = await repo.reservation_for_update(session, reservation_id)
    if reservation.state != "unknown":
        raise Conflict(details={"reason": "not_unknown", "state": reservation.state})
    amount = reservation.reserved_micro_inr
    if decision == "committed":
        if actual_micro_inr is None or not 0 <= actual_micro_inr <= amount:
            raise ValidationFailed(details={"errors": [{"field": "actual", "reason": "range"}]})
        await repo.adjust_counters(
            session,
            reservation.period_key,
            [GLOBAL, reservation.feature],
            reserved=-amount,
            unknown=-amount,
            committed=actual_micro_inr,
            now=now,
        )
        reservation.state = "committed"
        reservation.actual_micro_inr = actual_micro_inr
        reservation.authoritative_micro_inr = actual_micro_inr
    elif decision == "released":
        if actual_micro_inr is not None:
            raise ValidationFailed(details={"errors": [{"field": "actual", "reason": "forbidden"}]})
        await repo.adjust_counters(
            session,
            reservation.period_key,
            [GLOBAL, reservation.feature],
            reserved=-amount,
            unknown=-amount,
            now=now,
        )
        reservation.state = "released"
        reservation.release_reason = "reconciled_not_billed"
    else:
        raise ValidationFailed(details={"errors": [{"field": "decision", "reason": "invalid"}]})
    reservation.decided_at = now
    reservation.updated_at = now
    await session.flush()
    return {"reservation_id": reservation.id, "state": reservation.state}


async def capacity_snapshot(
    session: TransactionSession, *, now: dt.datetime, feature: Feature
) -> dict[str, dict[str, int] | None]:
    period = ist_month_key(now)
    return {
        GLOBAL: await repo.counters_snapshot(session, period, GLOBAL),
        feature.value: await repo.counters_snapshot(session, period, feature.value),
    }


def _view(row: AIReservation, *, replayed: bool) -> dict[str, Any]:
    return {
        "id": row.id,
        "state": row.state,
        "period": row.period_key,
        "feature": row.feature,
        "price_version_id": row.price_version_id,
        "reserved_micro_inr": int(row.reserved_micro_inr),
        "replayed": replayed,
    }
