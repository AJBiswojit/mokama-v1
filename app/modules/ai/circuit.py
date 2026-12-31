"""Redis-backed circuit breaker for one provider and feature (Prompt 19, Batch 19B).

States: ``closed`` (requests admitted), ``open`` (refused until the cooldown ends), ``half_open``
(exactly one recovery probe admitted at a time, holding a lease).

Rules:

* Every transition is one atomic Redis script, so concurrent instances agree.
* The probe lease carries a random token. A result is applied in ``half_open`` only when its token
  is still the current probe token. A stale probe whose lease has expired and was replaced cannot
  close or reopen the circuit.
* A result that arrives while the circuit is ``open`` is ignored.
* If Redis is unavailable, admission fails closed (``AIUnavailableError``). Non-AI functionality is
  unaffected because the breaker is consulted only before expenditure-bearing calls.

Thresholds are injected through ``BreakerPolicy`` and are not HTTP-editable.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any, Final, Literal

from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.modules.ai.budget import AIUnavailableError

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class BreakerPolicy:
    failure_threshold: int = 5
    cooldown_ms: int = 60_000
    probe_lease_ms: int = 30_000

    def __post_init__(self) -> None:
        if self.failure_threshold < 1 or self.cooldown_ms < 1 or self.probe_lease_ms < 1:
            raise ValueError("breaker thresholds must be positive")


@dataclass(frozen=True, slots=True)
class Probe:
    """Admission ticket. ``kind`` is ``closed`` (normal) or ``probe`` (the one recovery probe)."""

    kind: Literal["closed", "probe"]
    token: str


_ALLOW: Final = """
local k = KEYS[1]
local now = tonumber(ARGV[1])
local cooldown = tonumber(ARGV[2])
local lease = tonumber(ARGV[3])
local token = ARGV[4]
local state = redis.call('HGET', k, 'state') or 'closed'
if state == 'closed' then
  return {1, ''}
end
if state == 'open' then
  local opened = tonumber(redis.call('HGET', k, 'opened_at'))
  if now - opened < cooldown then
    return {0, opened + cooldown - now}
  end
  redis.call('HSET', k, 'state', 'half_open', 'probe_token', token, 'probe_until', now + lease)
  return {2, token}
end
local probe_until = tonumber(redis.call('HGET', k, 'probe_until') or '0')
if now < probe_until then
  return {0, probe_until - now}
end
redis.call('HSET', k, 'probe_token', token, 'probe_until', now + lease)
return {2, token}
"""

_RECORD: Final = """
local k = KEYS[1]
local now = tonumber(ARGV[1])
local threshold = tonumber(ARGV[2])
local success = ARGV[3] == '1'
local token = ARGV[4]
local kind = ARGV[5]
local state = redis.call('HGET', k, 'state') or 'closed'
if state == 'closed' then
  -- Only a result admitted in the closed state may count. A probe result that arrives after the
  -- circuit has closed is stale and is ignored.
  if kind ~= 'closed' then
    return 0
  end
  if success then
    redis.call('HSET', k, 'failures', 0)
    return 1
  end
  local failures = redis.call('HINCRBY', k, 'failures', 1)
  if failures >= threshold then
    redis.call('HSET', k, 'state', 'open', 'opened_at', now, 'failures', 0)
  end
  return 1
end
if state == 'half_open' then
  if kind ~= 'probe' or redis.call('HGET', k, 'probe_token') ~= token then
    return 0
  end
  if success then
    redis.call('HSET', k, 'state', 'closed', 'failures', 0, 'probe_token', '', 'probe_until', 0)
  else
    redis.call('HSET', k, 'state', 'open', 'opened_at', now, 'probe_token', '', 'probe_until', 0)
  end
  return 1
end
-- Open: late results from before the trip are ignored.
return 0
"""


_ABANDON: Final = """
local k = KEYS[1]
local token = ARGV[1]
if redis.call('HGET', k, 'state') == 'half_open'
   and redis.call('HGET', k, 'probe_token') == token then
  redis.call('HSET', k, 'probe_until', 0)
  return 1
end
return 0
"""


class CircuitBreaker:
    def __init__(
        self,
        client: Any,
        *,
        provider: str,
        feature: str,
        policy: BreakerPolicy = BreakerPolicy(),
    ) -> None:
        self._client = client
        self._key = f"ai:circuit:{provider}:{feature}"
        self._policy = policy

    async def allow(self, now: dt.datetime) -> Probe:
        """Admit a call or raise ``AIUnavailableError``. Fails closed when Redis is unavailable."""
        token = uuid.uuid4().hex
        try:
            raw = await self._client.register_script(_ALLOW)(
                keys=[self._key],
                args=[
                    _epoch_ms(now),
                    self._policy.cooldown_ms,
                    self._policy.probe_lease_ms,
                    token,
                ],
            )
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("ai_circuit_store_unavailable", error_type=type(exc).__name__)
            raise AIUnavailableError(details={"reason": "circuit_store_unavailable"}) from exc
        status = int(raw[0])
        if status == 0:
            raise AIUnavailableError(details={"reason": "circuit_open"})
        if status == 1:
            return Probe(kind="closed", token="")
        return Probe(kind="probe", token=token)

    async def abandon(self, probe: Probe, *, now: dt.datetime) -> bool:
        """Free a recovery probe that never reached the provider, so no lease is left orphaned.

        The circuit stays ``half_open`` and the next caller may probe at once. A closed-state
        admission holds no lease, so this is a no-op for it. Store errors are logged, not raised:
        the lease expires on its own.
        """
        if probe.kind != "probe":
            return False
        try:
            raw = await self._client.register_script(_ABANDON)(keys=[self._key], args=[probe.token])
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("ai_circuit_abandon_failed", error_type=type(exc).__name__)
            return False
        return int(raw) == 1

    async def record(self, probe: Probe, *, success: bool, now: dt.datetime) -> bool:
        """Apply one outcome. Returns False when ignored as stale. Never raises for store errors."""
        try:
            raw = await self._client.register_script(_RECORD)(
                keys=[self._key],
                args=[
                    _epoch_ms(now),
                    self._policy.failure_threshold,
                    "1" if success else "0",
                    probe.token,
                    probe.kind,
                ],
            )
        except (RedisError, OSError, TimeoutError) as exc:
            # The lease expires on its own, so a lost record cannot leave the circuit stuck.
            logger.warning("ai_circuit_record_failed", error_type=type(exc).__name__)
            return False
        return int(raw) == 1


def _epoch_ms(now: dt.datetime) -> int:
    if now.tzinfo is None:
        raise ValueError("clock value must be timezone-aware")
    return int(now.timestamp() * 1000)


__all__ = ["BreakerPolicy", "CircuitBreaker", "Probe"]
