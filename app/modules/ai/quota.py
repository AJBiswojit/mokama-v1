"""Individual AI usage quotas on shared Redis (Prompt 19, Batch 19A).

Scope and rules:

* Windows are fixed calendar windows in Asia/Kolkata (IST), computed from the injected clock:
  ``ist_day`` ends at the next IST midnight; ``hour`` ends at the next IST top of the hour. The
  sliding-window limiter in ``app.core.redis`` is not used because it cannot express a day boundary.
* The counter key is the account identifier, hashed. It is never the role, the session or the
  request, so a role switch, a token refresh or a new session cannot reset or bypass it.
* A charge is one atomic Redis script: it checks the limit, increments the counter and records a
  per-operation marker. The marker makes an idempotent replay a no-op (no second charge), and the
  script runs as one unit, so concurrent instances cannot exceed the limit.
* A refund is also one atomic script. It removes only the marker that the same operation created, so
  a stale or duplicate request cannot release another request's charge.
* Redis unavailable or failing raises ``AIUnavailableError`` (fail closed). A quota outage never
  permits provider spend, and it never weakens the monetary admission in ``budget``. Monetary
  budgets
  remain database-authoritative and are checked after the quota charge.
* Only a charge that is refused before provider submission is refunded. Once a submission is
  authorised the charge stays, because a provider attempt may have consumed capacity.

Speech-to-text has two limits that must move together: a request count and an audio-seconds total.
``charge_stt`` checks and increments both in one script, so a refusal on either leaves neither
changed. Per-account and global concurrency leases are in this module too, with ownership tokens:
only the holder of a token can release it.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from dataclasses import dataclass
from typing import Any, Final, Literal

from redis.exceptions import RedisError

from app.core.errors import AppError
from app.core.logging import get_logger
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.pricing import IST

logger = get_logger(__name__)

Window = Literal["ist_day", "rolling_hour"]


@dataclass(frozen=True)
class QuotaPolicy:
    """One approved individual quota. Limits come from the owner-approved policy (DECISIONS.md)."""

    name: str
    window: Window
    limit: int


#: Approved job-parsing quota: 30 requests per employer account per IST day.
JOB_PARSE_DAILY: Final = QuotaPolicy(name="job_parse", window="ist_day", limit=30)

#: Approved TTS quota: 60 requests per account per rolling 60 minutes. Cache hits are included.
TTS_HOURLY: Final = QuotaPolicy(name="tts", window="rolling_hour", limit=60)

#: Approved AI feedback quota: 60 requests per account per rolling 60 minutes.
AI_FEEDBACK_HOURLY: Final = QuotaPolicy(name="ai_feedback", window="rolling_hour", limit=60)

ROLLING_WINDOW_MS: Final = 3_600_000


class AIRateLimitedError(AppError):
    """Individual AI quota exhausted (429). Carries only the wait time, never the counts."""

    code = "AI_RATE_LIMITED"
    http_status = 429
    message_code = "error.rate_limited"
    default_message = "Too many requests. Please try again shortly."

    def __init__(self, *, retry_after: int) -> None:
        wait = max(1, retry_after)
        super().__init__(
            details={"retry_after_seconds": wait},
            headers={"Retry-After": str(wait)},
        )


_CHARGE_SCRIPT: Final = """
local counter = KEYS[1]
local marker = KEYS[2]
local limit = tonumber(ARGV[1])
local cost = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local token = ARGV[4]
if redis.call('EXISTS', marker) == 1 then
  return {2, tonumber(redis.call('GET', counter) or '0')}
end
local current = tonumber(redis.call('GET', counter) or '0')
if current + cost > limit then
  return {0, current}
end
local new_value = redis.call('INCRBY', counter, cost)
redis.call('EXPIRE', counter, ttl)
redis.call('SET', marker, token, 'EX', ttl)
return {1, new_value}
"""

_REFUND_SCRIPT: Final = """
if redis.call('GET', KEYS[2]) == ARGV[1] then
  redis.call('DEL', KEYS[2])
  local value = redis.call('DECRBY', KEYS[1], tonumber(ARGV[2]))
  if value < 0 then
    redis.call('SET', KEYS[1], 0, 'KEEPTTL')
  end
  return 1
end
return 0
"""

# Rolling 60-minute window. Each charge is a member of a sorted set scored by its time in ms.
# Entries older than the window are removed atomically before the limit check, so capacity returns
# exactly as earlier charges leave the window, and a fixed clock-hour boundary never resets it.
# The marker lives for twice the window, so a replay after the entries have aged out is still not a
# new charge.
_ROLLING_CHARGE_SCRIPT: Final = """
local zkey = KEYS[1]
local marker = KEYS[2]
local limit = tonumber(ARGV[1])
local now = tonumber(ARGV[2])
local window = tonumber(ARGV[3])
local token = ARGV[4]
if redis.call('EXISTS', marker) == 1 then
  return {2, redis.call('ZCARD', zkey)}
end
redis.call('ZREMRANGEBYSCORE', zkey, '-inf', now - window)
local count = redis.call('ZCARD', zkey)
if count + 1 > limit then
  local oldest = redis.call('ZRANGE', zkey, 0, 0, 'WITHSCORES')
  local free_at = tonumber(oldest[2]) + window
  return {0, free_at - now}
end
redis.call('ZADD', zkey, now, token)
redis.call('PEXPIRE', zkey, window)
redis.call('SET', marker, token, 'PX', window * 2)
return {1, count + 1}
"""

_ROLLING_REFUND_SCRIPT: Final = """
if redis.call('GET', KEYS[2]) == ARGV[1] then
  redis.call('DEL', KEYS[2])
  redis.call('ZREM', KEYS[1], ARGV[1])
  return 1
end
return 0
"""


@dataclass(frozen=True)
class Charge:
    """A recorded charge. ``outcome`` is ``charged`` (counted now) or ``replayed`` (counted
    before)."""

    counter_key: str
    marker_key: str
    token: str
    outcome: Literal["charged", "replayed"]
    kind: Literal["fixed", "rolling"] = "fixed"


def window_bounds(window: Window, now: dt.datetime) -> tuple[str, int]:
    """Calendar label and seconds remaining for the IST day window.

    Only ``ist_day`` has a calendar boundary. Rolling windows have no label and never reset at a
    clock boundary, so asking for one here is refused rather than guessed.
    """
    if window != "ist_day":
        raise ValueError("only the IST day window has a calendar boundary")
    if now.tzinfo is None:
        raise ValueError("clock value must be timezone-aware")
    local = now.astimezone(IST)
    label = local.date().isoformat()
    end = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(0), tzinfo=IST)
    remaining = int((end - local).total_seconds())
    return label, max(1, remaining)


def _account_digest(account: uuid.UUID) -> str:
    return hashlib.sha256(f"ai-quota:{account}".encode()).hexdigest()[:32]


def operation_digest(scoped_key: str) -> str:
    """Non-identifying operation identity. ``scoped_key`` is already account-scoped."""
    return hashlib.sha256(f"ai-quota-op:{scoped_key}".encode()).hexdigest()


def keys_for(
    policy: QuotaPolicy, *, account: uuid.UUID, op: str, now: dt.datetime
) -> tuple[str, str]:
    if policy.window == "rolling_hour":
        # Rolling windows have no calendar label: the key does not depend on the date at all.
        counter = f"ai:rquota:{policy.name}:{_account_digest(account)}"
    else:
        label, _ttl = window_bounds(policy.window, now)
        counter = f"ai:quota:{policy.name}:{_account_digest(account)}:{label}"
    marker = f"ai:quota-op:{policy.name}:{_account_digest(account)}:{op}"
    return counter, marker


async def charge(
    client: Any,
    *,
    policy: QuotaPolicy,
    account: uuid.UUID,
    op: str,
    now: dt.datetime,
) -> Charge:
    """Charge one operation against ``policy``. Raises ``AIRateLimitedError`` or
    ``AIUnavailableError``. Daily windows use IST calendar boundaries; rolling windows use the
    injected clock alone."""
    counter, marker = keys_for(policy, account=account, op=op, now=now)
    token = uuid.uuid4().hex
    rolling = policy.window == "rolling_hour"
    if rolling:
        script, args = (
            _ROLLING_CHARGE_SCRIPT,
            [
                policy.limit,
                _epoch_ms(now),
                ROLLING_WINDOW_MS,
                token,
            ],
        )
    else:
        _label, ttl = window_bounds(policy.window, now)
        script, args = _CHARGE_SCRIPT, [policy.limit, 1, ttl, token]
    try:
        raw = await client.register_script(script)(keys=[counter, marker], args=args)
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("ai_quota_store_unavailable", error_type=type(exc).__name__)
        raise AIUnavailableError(details={"reason": "quota_store_unavailable"}) from exc
    status = int(raw[0])
    if status == 0:
        if rolling:
            # Ceiling in seconds: the wait until the oldest charge leaves the window.
            wait = -(-int(raw[1]) // 1000)
            raise AIRateLimitedError(retry_after=wait)
        raise AIRateLimitedError(retry_after=ttl)
    outcome: Literal["charged", "replayed"] = "replayed" if status == 2 else "charged"
    return Charge(
        counter_key=counter,
        marker_key=marker,
        token=token,
        outcome=outcome,
        kind="rolling" if rolling else "fixed",
    )


def _epoch_ms(now: dt.datetime) -> int:
    if now.tzinfo is None:
        raise ValueError("clock value must be timezone-aware")
    return int(now.timestamp() * 1000)


async def refund(client: Any, charge_record: Charge, *, cost: int = 1) -> None:
    """Undo a charge that was refused before submission. Only the creating operation can undo it."""
    if charge_record.outcome != "charged":
        return
    script = _ROLLING_REFUND_SCRIPT if charge_record.kind == "rolling" else _REFUND_SCRIPT
    args: list[Any] = (
        [charge_record.token]
        if charge_record.kind == "rolling"
        else [
            charge_record.token,
            cost,
        ]
    )
    try:
        await client.register_script(script)(
            keys=[charge_record.counter_key, charge_record.marker_key],
            args=args,
        )
    except (RedisError, OSError, TimeoutError) as exc:
        # The original refusal is what the caller must see. An unrefunded charge only over-counts,
        # which fails closed, so it is recorded rather than masking the refusal.
        logger.warning("ai_quota_refund_failed", error_type=type(exc).__name__)


# ---------------------------------------------------------------------------------------------
# Speech-to-text: owner-approved limits (DECISIONS.md, Prompt 19 Batch 19C-1).
# ---------------------------------------------------------------------------------------------

STT_DAILY_REQUESTS: Final = QuotaPolicy(name="stt_requests", window="ist_day", limit=20)
STT_DAILY_SECONDS: Final = QuotaPolicy(name="stt_seconds", window="ist_day", limit=300)
STT_ACCOUNT_CONCURRENCY: Final = 1
STT_GLOBAL_CONCURRENCY: Final = 16
#: Lease lifetime. It must exceed the provider deadline (60 s) plus settlement, so a live owner
#: never loses its lease mid-request. A crashed owner's lease expires within this bound.
STT_LEASE_TTL_MS: Final = 120_000
STT_MAX_CHARGE_SECONDS: Final = 30

_STT_CHARGE_SCRIPT: Final = """
local c1, c2, marker = KEYS[1], KEYS[2], KEYS[3]
local limit1, cost1 = tonumber(ARGV[1]), tonumber(ARGV[2])
local limit2, cost2 = tonumber(ARGV[3]), tonumber(ARGV[4])
local ttl, token = tonumber(ARGV[5]), ARGV[6]
if redis.call('EXISTS', marker) == 1 then
  return {2, 0}
end
local v1 = tonumber(redis.call('GET', c1) or '0')
local v2 = tonumber(redis.call('GET', c2) or '0')
if v1 + cost1 > limit1 then return {0, 1} end
if v2 + cost2 > limit2 then return {0, 2} end
redis.call('INCRBY', c1, cost1)
redis.call('EXPIRE', c1, ttl)
redis.call('INCRBY', c2, cost2)
redis.call('EXPIRE', c2, ttl)
redis.call('SET', marker, token, 'EX', ttl)
return {1, 0}
"""

_STT_REFUND_SCRIPT: Final = """
if redis.call('GET', KEYS[3]) == ARGV[1] then
  redis.call('DEL', KEYS[3])
  local v1 = redis.call('DECRBY', KEYS[1], tonumber(ARGV[2]))
  if v1 < 0 then redis.call('SET', KEYS[1], 0, 'KEEPTTL') end
  local v2 = redis.call('DECRBY', KEYS[2], tonumber(ARGV[3]))
  if v2 < 0 then redis.call('SET', KEYS[2], 0, 'KEEPTTL') end
  return 1
end
return 0
"""

# Acquire both leases or neither. Expired global members are pruned first, so a crashed owner's
# slot returns by itself after its bounded TTL.
_LEASE_ACQUIRE_SCRIPT: Final = """
local acct, global = KEYS[1], KEYS[2]
local token, ttl_ms = ARGV[1], tonumber(ARGV[2])
local now_ms, limit = tonumber(ARGV[3]), tonumber(ARGV[4])
if redis.call('EXISTS', acct) == 1 then return 0 end
redis.call('ZREMRANGEBYSCORE', global, '-inf', now_ms)
if redis.call('ZCARD', global) >= limit then return -1 end
redis.call('SET', acct, token, 'PX', ttl_ms)
redis.call('ZADD', global, now_ms + ttl_ms, token)
redis.call('PEXPIRE', global, ttl_ms + 60000)
return 1
"""

# Ownership check before a new attempt: the account slot must still hold this token. A superseded
# owner (its TTL expired and a newer owner acquired) is refused, so it cannot start a submission.
_LEASE_HELD_SCRIPT: Final = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return 1 end
return 0
"""

# Release only what this token owns. An expired owner whose account slot was re-acquired leaves
# the newer owner's key untouched.
_LEASE_RELEASE_SCRIPT: Final = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1])
end
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
"""


@dataclass(frozen=True)
class SttCharge:
    counter_keys: tuple[str, str]
    marker_key: str
    token: str
    costs: tuple[int, int]
    outcome: Literal["charged", "replayed"]


@dataclass(frozen=True)
class SttLease:
    account_key: str
    global_key: str
    token: str


def _stt_digest(account: uuid.UUID) -> str:
    return _account_digest(account)


async def charge_stt(
    client: Any,
    *,
    account: uuid.UUID,
    op: str,
    now: dt.datetime,
    seconds: int,
) -> SttCharge:
    """Charge one speech request: one request and ``seconds`` audio seconds, atomically.

    ``seconds`` is the validated, rounded-up billable duration. Each request costs at least one
    second, so repeated sub-second requests cannot evade the seconds limit. Raises
    ``AIRateLimitedError`` (no counter changes) or ``AIUnavailableError`` (fail closed).
    """
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise ValueError("seconds must be an integer")
    if not 1 <= seconds <= STT_MAX_CHARGE_SECONDS:
        raise ValueError("seconds outside the approved speech range")
    label, ttl = window_bounds("ist_day", now)
    digest = _stt_digest(account)
    c1 = f"ai:quota:{STT_DAILY_REQUESTS.name}:{digest}:{label}"
    c2 = f"ai:quota:{STT_DAILY_SECONDS.name}:{digest}:{label}"
    marker = f"ai:quota-op:stt:{digest}:{op}"
    token = uuid.uuid4().hex
    args = [STT_DAILY_REQUESTS.limit, 1, STT_DAILY_SECONDS.limit, seconds, ttl, token]
    try:
        raw = await client.register_script(_STT_CHARGE_SCRIPT)(keys=[c1, c2, marker], args=args)
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("ai_quota_store_unavailable", error_type=type(exc).__name__)
        raise AIUnavailableError(details={"reason": "quota_store_unavailable"}) from exc
    status = int(raw[0])
    if status == 0:
        # Both counters are unchanged. Retry only after the daily window resets.
        raise AIRateLimitedError(retry_after=ttl)
    outcome: Literal["charged", "replayed"] = "replayed" if status == 2 else "charged"
    return SttCharge(
        counter_keys=(c1, c2),
        marker_key=marker,
        token=token,
        costs=(1, seconds),
        outcome=outcome,
    )


async def refund_stt(client: Any, charge_record: SttCharge) -> None:
    """Undo a charge refused before submission. Only the creating operation can undo it."""
    if charge_record.outcome != "charged":
        return
    try:
        await client.register_script(_STT_REFUND_SCRIPT)(
            keys=[*charge_record.counter_keys, charge_record.marker_key],
            args=[charge_record.token, *charge_record.costs],
        )
    except (RedisError, OSError, TimeoutError) as exc:
        # Over-counting fails closed; the original refusal is what the caller must see.
        logger.warning("ai_stt_quota_refund_failed", error_type=type(exc).__name__)


async def acquire_stt_lease(client: Any, *, account: uuid.UUID, now: dt.datetime) -> SttLease:
    """Acquire the account slot and a global slot, or refuse. Returns the owned lease."""
    digest = _stt_digest(account)
    lease = SttLease(
        account_key=f"ai:stt-lease:account:{digest}",
        global_key="ai:stt-lease:global",
        token=uuid.uuid4().hex,
    )
    try:
        result = await client.register_script(_LEASE_ACQUIRE_SCRIPT)(
            keys=[lease.account_key, lease.global_key],
            args=[lease.token, STT_LEASE_TTL_MS, _epoch_ms(now), STT_GLOBAL_CONCURRENCY],
        )
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("ai_stt_lease_unavailable", error_type=type(exc).__name__)
        raise AIUnavailableError(details={"reason": "lease_store_unavailable"}) from exc
    if int(result) != 1:
        # Concurrency refusal. Nothing was reserved, so there is nothing to release.
        raise AIRateLimitedError(retry_after=5)
    return lease


async def stt_lease_held(client: Any, lease: SttLease) -> bool:
    """True only while this exact token still owns the account slot. Fails closed."""
    try:
        raw = await client.register_script(_LEASE_HELD_SCRIPT)(
            keys=[lease.account_key], args=[lease.token]
        )
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("ai_stt_lease_check_unavailable", error_type=type(exc).__name__)
        raise AIUnavailableError(details={"reason": "lease_store_unavailable"}) from exc
    return int(raw) == 1


async def release_stt_lease(client: Any, lease: SttLease) -> None:
    """Release only this token's lease. Failure is logged; the TTL bounds the damage."""
    try:
        await client.register_script(_LEASE_RELEASE_SCRIPT)(
            keys=[lease.account_key, lease.global_key], args=[lease.token]
        )
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("ai_stt_lease_release_failed", error_type=type(exc).__name__)


__all__ = [
    "AI_FEEDBACK_HOURLY",
    "JOB_PARSE_DAILY",
    "STT_DAILY_REQUESTS",
    "STT_DAILY_SECONDS",
    "TTS_HOURLY",
    "AIRateLimitedError",
    "Charge",
    "QuotaPolicy",
    "SttCharge",
    "SttLease",
    "acquire_stt_lease",
    "charge",
    "charge_stt",
    "keys_for",
    "operation_digest",
    "refund",
    "refund_stt",
    "release_stt_lease",
    "window_bounds",
]
