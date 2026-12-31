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

Concurrency leases (STT per-account and global limits) are not part of this module yet. They belong
to
the speech feature (Batch 19B), where they are required; no lease helper is delivered without a
caller.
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


__all__ = [
    "AI_FEEDBACK_HOURLY",
    "JOB_PARSE_DAILY",
    "TTS_HOURLY",
    "AIRateLimitedError",
    "Charge",
    "QuotaPolicy",
    "charge",
    "keys_for",
    "operation_digest",
    "refund",
    "window_bounds",
]
