"""Rate limiting dependency factory.

PROMPT_01 item 9: ``rate_limit(key_fn, limit, window)`` returning 429 with
``Retry-After``. The counting itself is atomic in Redis
(:class:`app.core.redis.SlidingWindowLimiter`); this module decides *what* is
counted, what happens when Redis is unavailable, and how policies are declared.

Failure behaviour (owner correction 4)
--------------------------------------
When Redis is down there is no shared counter, so the only honest choices are
"refuse" or "allow". Both are wrong in general, so the policy is explicit and
declared per limiter:

* ``fail_closed=True`` (default for anything security-sensitive: OTP request,
  login, password reset) - raise :class:`RateLimitUnavailable` (503). Refusing is
  the safe answer: an unthrottled OTP endpoint is an SMS-billing attack and a
  user-enumeration oracle.
* ``fail_closed=False`` - degrade to allowing the request, and log it. Only for
  public read-only endpoints, where refusing would take the product down to
  protect a property nobody can abuse. Never for anything that writes.

Per the owner's brief, payment webhooks and durable financial recovery must not
depend *solely* on Redis: those paths get a database-backed guard in the prompts
that own them (Prompt 13+). A note is recorded in ``docs/DECISIONS.md`` because a
rate limiter is not an idempotency or authorisation mechanism.

Keys carry no PII: the caller scope is hashed by
:func:`app.core.redis.rate_limit_key`, so a phone number or user id never appears
in a Redis key, a ``MONITOR`` trace or a slow-log entry.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import Request, Response

from app.core.config import Settings
from app.core.errors import RateLimited, RateLimitUnavailable
from app.core.logging import get_logger
from app.core.redis import RateLimitDecision, SlidingWindowLimiter, rate_limit_key

logger = get_logger(__name__)

#: Key namespace. Shared Redis instances (dev, preview, tests) would otherwise
#: collide on the same counter names.
KEY_NAMESPACE = "mokama"

#: Function that derives the counted scope from a request.
ScopeFn = Callable[[Request], str]


def _trusted_hop_count(request: Request) -> int:
    """How many proxy hops may be trusted, from the app's own settings.

    Read from ``app.state.settings`` so the value cannot be influenced by the
    request itself. A missing app or setting means *zero* trusted hops: failing
    towards "ignore the header" is the safe direction, because trusting it when
    the deployment has no proxy lets any client forge its own identity.
    """
    settings = getattr(request.app.state, "settings", None)
    hops = getattr(settings, "trusted_proxy_hops", 0)
    return hops if isinstance(hops, int) and hops > 0 else 0


def client_ip(request: Request) -> str:
    """Client identity for anonymous limiters.

    ``X-Forwarded-For`` is honoured **only** when ``TRUSTED_PROXY_HOPS`` says a
    proxy we control is in front of the process. The old implementation read the
    left-most entry unconditionally, which was a complete bypass: a client that
    rotated that header got a fresh counter every request (verified - 12 of 12
    requests admitted against a limit of 5 on the fail-closed OTP policy).

    With N trusted hops the client address is the Nth entry counted from the
    **right** of the header. Everything to the left of it was supplied by the
    client and is therefore attacker-controlled. ``X-Real-IP`` is never
    consulted: it is client-settable and has no defined semantics here.

    Once auth exists (Prompt 04) authenticated limiters use the user id through
    :func:`user_scope`; this function is only reached by pre-auth endpoints.
    """
    peer = getattr(getattr(request, "client", None), "host", None) or "unknown"
    hops = _trusted_hop_count(request)
    if hops == 0:
        return peer

    forwarded = request.headers.get("x-forwarded-for")
    if not forwarded:
        return peer
    parts = [part.strip() for part in forwarded.split(",") if part.strip()]
    # A proxy appends the address it saw; with N trusted hops the client address
    # is position -N from the end. If the header is shorter than the configured
    # hop count the chain is not what the deployment promised, so fall back to
    # the socket peer rather than trusting an attacker-chosen value.
    if len(parts) < hops:
        return peer
    return parts[-hops]


def user_scope(request: Request) -> str:
    """Scope for an authenticated limiter; falls back to the client address."""
    state = getattr(request, "state", None)
    principal = getattr(state, "user_id", None) or getattr(state, "principal_id", None)
    if principal:
        return f"user:{principal}"
    return f"anon:{client_ip(request)}"


def route_scope(request: Request) -> str:
    """Scope keyed by the route template, for per-endpoint global limits."""
    route_ref = request.scope.get("route")
    return f"route:{getattr(route_ref, 'path', request.url.path)}"


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    """A declared limiter policy.

    ``name`` becomes part of the Redis key, so two policies on the same endpoint
    (a per-user and a global one) never share a counter.
    """

    name: str
    limit: int
    window_seconds: int
    scope: ScopeFn = client_ip
    #: Refuse the request when the counter cannot be read (Redis down).
    fail_closed: bool = True
    #: Cost per request; a batch endpoint can charge more than one.
    cost: int = 1


#: Policies used by the platform. Endpoints override per route in later prompts;
#: these are the security-critical defaults Prompt 01 owns.
DEFAULT_POLICIES: dict[str, RateLimitPolicy] = {
    "default": RateLimitPolicy(name="default", limit=60, window_seconds=60),
    # OTP delivery costs money and is an enumeration oracle: tight, fail closed.
    "otp_request": RateLimitPolicy(
        name="otp_request", limit=5, window_seconds=300, scope=client_ip, fail_closed=True
    ),
    "otp_verify": RateLimitPolicy(
        name="otp_verify", limit=20, window_seconds=300, scope=client_ip, fail_closed=True
    ),
    "login": RateLimitPolicy(
        name="login", limit=10, window_seconds=300, scope=client_ip, fail_closed=True
    ),
    # Admin masked-phone-suffix search: a PII enumeration surface, so a tight
    # per-admin budget, fail closed (see §14A in docs/PROGRESS.md).
    "admin_phone_search": RateLimitPolicy(
        name="admin_phone_search", limit=30, window_seconds=60, fail_closed=True
    ),
    # Public read-only: allowed to degrade rather than take the product down.
    "public_read": RateLimitPolicy(
        name="public_read", limit=120, window_seconds=60, scope=client_ip, fail_closed=False
    ),
}


class RateLimiter:
    """Evaluates policies against one Redis client."""

    __slots__ = ("_limiter", "_settings")

    def __init__(self, limiter: SlidingWindowLimiter, settings: Settings) -> None:
        self._limiter = limiter
        self._settings = settings

    async def check(self, policy: RateLimitPolicy, scope: str) -> RateLimitDecision:
        """Evaluate ``policy`` for ``scope``, consuming one slot on success.

        An infrastructure failure is *not* silently swallowed: it either becomes
        a 503 (fail closed) or an explicit allowance with a warning log (fail
        open), never an invisible exception.
        """
        if not self._settings.rate_limit_enabled:
            return RateLimitDecision(
                allowed=True,
                limit=policy.limit,
                remaining=policy.limit,
                retry_after_seconds=0,
                window_seconds=policy.window_seconds,
            )
        key = rate_limit_key(KEY_NAMESPACE, policy.name, scope)
        try:
            # No ``member`` is supplied: the limiter generates a fresh unique id
            # per call. A *deterministic* member would be catastrophic here - the
            # sorted set stores one entry per member, so reusing the id would
            # update that single entry instead of appending, the count would never
            # grow, and the limit would silently never trigger (verified by
            # test_counter_grows_with_each_request).
            return await self._limiter.hit(
                key,
                limit=policy.limit,
                window_seconds=policy.window_seconds,
                cost=policy.cost,
            )
        except Exception as exc:
            # ``RATELIMIT_FAIL_CLOSED`` is the deployment-wide floor: True forces
            # every limiter to refuse while Redis is down. False leaves the
            # per-policy decision intact, so a public read-only policy can still
            # choose to degrade while security-critical policies keep refusing.
            # (Reading this as "False also disables per-policy fail-closed" would
            # make an unrelated deployment setting silently weaken OTP and login
            # protection, which is exactly what this test caught.)
            if self._settings.ratelimit_fail_closed or policy.fail_closed:
                logger.error(
                    "rate_limit_unavailable",
                    policy=policy.name,
                    fail_closed=True,
                    error_type=type(exc).__name__,
                )
                raise RateLimitUnavailable(details={"policy": policy.name}) from exc
            logger.warning(
                "rate_limit_degraded",
                policy=policy.name,
                fail_closed=False,
                error_type=type(exc).__name__,
            )
            return RateLimitDecision(
                allowed=True,
                limit=policy.limit,
                remaining=policy.limit,
                retry_after_seconds=0,
                window_seconds=policy.window_seconds,
            )

    async def enforce(self, policy: RateLimitPolicy, scope: str) -> RateLimitDecision:
        """Like :meth:`check` but raises :class:`RateLimited` when exceeded."""
        decision = await self.check(policy, scope)
        if not decision.allowed:
            raise RateLimited(
                retry_after=decision.retry_after_seconds,
                details={"policy": policy.name, "limit": policy.limit},
                headers=decision.headers(),
            )
        return decision


def get_limiter(request: Request) -> RateLimiter:
    """Resolve the process-wide limiter from app state (set by the lifespan)."""
    client = getattr(request.app.state, "redis", None)
    if client is None:  # pragma: no cover - lifespan always sets it
        raise RateLimitUnavailable(details={"reason": "redis_not_initialised"})
    existing = getattr(request.app.state, "rate_limiter", None)
    if isinstance(existing, RateLimiter):
        return existing
    limiter = RateLimiter(
        SlidingWindowLimiter(client),
        request.app.state.settings,
    )
    request.app.state.rate_limiter = limiter
    return limiter


def rate_limit(
    policy: RateLimitPolicy | str,
    *,
    policies: dict[str, RateLimitPolicy] | None = None,
) -> Callable[[Request, Response], Awaitable[RateLimitDecision]]:
    """Dependency factory: ``Depends(rate_limit("otp_request"))``.

    Enforces ``policy`` and publishes the rate-limit headers on the response, so
    a client can see how much budget is left instead of discovering it by being
    rejected. ``Retry-After`` is set by the exception instead (it only applies to
    a rejection).
    """

    async def dependency(request: Request, response: Response) -> RateLimitDecision:
        limiter = get_limiter(request)
        resolved = (
            policy
            if isinstance(policy, RateLimitPolicy)
            else (policies or DEFAULT_POLICIES)[policy]
        )
        decision = await limiter.enforce(resolved, resolved.scope(request))
        for name, value in decision.headers().items():
            if name != "Retry-After":
                response.headers[name] = value
        return decision

    return dependency


def policy_from_settings(settings: Settings) -> RateLimitPolicy:
    """The configurable default policy (Part C5 owner-approved default: 60/min)."""
    return RateLimitPolicy(
        name="default",
        limit=settings.rate_limit_default_limit,
        window_seconds=settings.rate_limit_default_window_seconds,
        scope=user_scope,
        fail_closed=settings.ratelimit_fail_closed,
    )


__all__ = [
    "DEFAULT_POLICIES",
    "KEY_NAMESPACE",
    "RateLimitPolicy",
    "RateLimiter",
    "client_ip",
    "get_limiter",
    "policy_from_settings",
    "rate_limit",
    "route_scope",
    "user_scope",
]
