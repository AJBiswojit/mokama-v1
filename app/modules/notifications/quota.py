"""Fail-closed per-user/global daily external-channel limits over shared Redis."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import redis.asyncio as redis_asyncio

from app.core.redis import RateLimitDecision, SlidingWindowLimiter, rate_limit_key


class FreshSettings(Protocol):
    async def get_fresh(self, key: str) -> Any: ...


@dataclass(frozen=True, slots=True)
class QuotaResult:
    allowed: bool
    retry_after_seconds: int = 0


class QuotaConfigurationError(RuntimeError):
    """Missing approved quota or rate card disables an external channel."""


class NotificationQuota:
    def __init__(self, redis: redis_asyncio.Redis, settings_service: FreshSettings) -> None:
        self.limiter = SlidingWindowLimiter(redis)
        self.settings_service = settings_service

    async def reserve(
        self,
        *,
        user_id: str,
        channel: str,
        estimated_cost_paise: int | None,
    ) -> QuotaResult:
        if channel not in {"sms", "whatsapp", "email"}:
            return QuotaResult(allowed=True)
        prefix = {
            "sms": "NOTIFICATION_SMS",
            "whatsapp": "NOTIFICATION_WHATSAPP",
            "email": "NOTIFICATION_EMAIL",
        }[channel]
        user_cap = await self.settings_service.get_fresh(f"{prefix}_USER_DAILY_CAP")
        global_cap = await self.settings_service.get_fresh(f"{prefix}_GLOBAL_DAILY_CAP")
        spend_cap = await self.settings_service.get_fresh(f"{prefix}_DAILY_SPEND_CAP_PAISE")
        if (
            type(user_cap) is not int
            or type(global_cap) is not int
            or type(spend_cap) is not int
            or estimated_cost_paise is None
            or estimated_cost_paise < 0
        ):
            raise QuotaConfigurationError("approved channel quotas and rate card are required")

        checks: list[tuple[str, int, int]] = [
            ("user", user_cap, 1),
            ("global", global_cap, 1),
            ("spend", spend_cap, max(1, estimated_cost_paise)),
        ]
        # Each request consumes the previous quota reservation even if a later
        # check refuses. This is deliberately conservative: it can underutilize
        # capacity but can never bypass a configured cap after partial failure.
        for scope, limit, cost in checks:
            key = rate_limit_key(
                "mokama",
                f"notification:{channel}:{scope}",
                user_id if scope == "user" else channel,
            )
            decision: RateLimitDecision = await self.limiter.hit(
                key,
                limit=limit,
                window_seconds=24 * 60 * 60,
                cost=cost,
            )
            if not decision.allowed:
                return QuotaResult(False, decision.retry_after_seconds)
        return QuotaResult(True)
