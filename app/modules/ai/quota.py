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

Window = Literal["ist_day", "hour"]


@dataclass(frozen=True)
class QuotaPolicy:
    """One approved individual quota. Limits come from the owner-approved policy (DECISIONS.md)."""

    name: str
    window: Window
    limit: int


#: Approved job-parsing quota: 30 requests per employer account per IST day.
JOB_PARSE_DAILY: Final = QuotaPolicy(name="job_parse", window="ist_day", limit=30)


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


@dataclass(frozen=True)
class Charge:
    """A recorded charge. ``outcome`` is ``charged`` (counted now) or ``replayed`` (counted
    before)."""

    counter_key: str
    marker_key: str
    token: str
    outcome: Literal["charged", "replayed"]


def window_bounds(window: Window, now: dt.datetime) -> tuple[str, int]:
    """Stable window label and the seconds remaining until the window ends, in IST."""
    local = now.astimezone(IST)
    if window == "ist_day":
        label = local.date().isoformat()
        end = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(0), tzinfo=IST)
    else:
        label = local.strftime("%Y-%m-%dT%H")
        floor = local.replace(minute=0, second=0, microsecond=0)
        end = floor + dt.timedelta(hours=1)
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
    ``AIUnavailableError``."""
    _label, ttl = window_bounds(policy.window, now)
    counter, marker = keys_for(policy, account=account, op=op, now=now)
    token = uuid.uuid4().hex
    try:
        raw = await client.register_script(_CHARGE_SCRIPT)(
            keys=[counter, marker],
            args=[policy.limit, 1, ttl, token],
        )
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("ai_quota_store_unavailable", error_type=type(exc).__name__)
        raise AIUnavailableError(details={"reason": "quota_store_unavailable"}) from exc
    status = int(raw[0])
    if status == 0:
        raise AIRateLimitedError(retry_after=ttl)
    outcome: Literal["charged", "replayed"] = "replayed" if status == 2 else "charged"
    return Charge(counter_key=counter, marker_key=marker, token=token, outcome=outcome)


async def refund(client: Any, charge_record: Charge, *, cost: int = 1) -> None:
    """Undo a charge that was refused before submission. Only the creating operation can undo it."""
    if charge_record.outcome != "charged":
        return
    try:
        await client.register_script(_REFUND_SCRIPT)(
            keys=[charge_record.counter_key, charge_record.marker_key],
            args=[charge_record.token, cost],
        )
    except (RedisError, OSError, TimeoutError) as exc:
        # The original refusal is what the caller must see. An unrefunded charge only over-counts,
        # which fails closed, so it is recorded rather than masking the refusal.
        logger.warning("ai_quota_refund_failed", error_type=type(exc).__name__)


__all__ = [
    "JOB_PARSE_DAILY",
    "AIRateLimitedError",
    "Charge",
    "QuotaPolicy",
    "charge",
    "keys_for",
    "operation_digest",
    "refund",
    "window_bounds",
]
