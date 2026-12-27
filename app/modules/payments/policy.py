"""Pure integer-paise policy and immutable booking financial terms (Prompt 14)."""

from __future__ import annotations

import datetime as dt
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.core.errors import Conflict

FINANCIAL_KEYS = frozenset(
    {
        "financial_terms_version",
        "funding_plan_effective",
        "worker_commission_bps",
        "platform_fee_bps",
        "platform_fee_payer",
        "gateway_fee_payer",
        "gateway_fee_budget_paise",
        "funding_window_seconds",
        "funding_cutoff_before_start_seconds",
        "order_ttl_seconds",
        "hold_buffer_days",
        "provider_max_hold_days",
        "minimum_dispute_seconds",
        "cancel_free_window_hours",
        "cancel_late_comp_pct",
        "cancel_after_arrival_pct",
        "next_day_funding_target",
        "next_day_reminder_18",
        "next_day_reminder_1930",
        "hold_warning_seconds",
    }
)


def rounded(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return int(
        (Decimal(numerator) / Decimal(denominator)).to_integral_value(rounding=ROUND_HALF_UP)
    )


def split(amount: int, percentage: int) -> tuple[int, int]:
    if (
        type(amount) is not int
        or amount < 0
        or type(percentage) is not int
        or not 0 <= percentage <= 100
    ):
        raise ValueError("invalid settlement percentage")
    worker = rounded(amount * percentage, 100)
    return worker, amount - worker


def hourly_amount(rate: int, minutes: int) -> int:
    return rounded(rate * minutes, 60)


async def financial_terms(
    settings: Any, *, requested_plan: str, job_type: str, days: int, mock: bool
) -> dict[str, Any]:
    async def value(key: str) -> Any:
        return await settings.get(key)

    cap = int(await value("FULL_UPFRONT_MAX_DAYS"))
    plan = (
        "full_upfront"
        if job_type == "per_hour" or days == 1
        else ("per_day_tranche" if days > cap else requested_plan)
    )
    if job_type == "per_hour":
        plan = "full_upfront"
    hold = int(await value("HOLD_BUFFER_DAYS"))
    minimum = int(await value("MIN_DISPUTE_WINDOW_SECONDS"))
    provider_cap = await value("PROVIDER_MAX_HOLD_DAYS")
    if provider_cap is None:
        if not mock:
            raise Conflict(details={"reason": "provider_hold_cap_unverified"})
        # Explicit synthetic fixture capability only; never a real-provider claim.
        provider_cap = 30
    provider_cap = int(provider_cap)
    if hold * 86400 < minimum:
        raise Conflict(details={"reason": "hold_shortens_minimum_dispute_window"})
    if provider_cap * 86400 < minimum:
        raise Conflict(details={"reason": "provider_hold_insufficient"})
    if plan == "full_upfront" and job_type == "per_day" and days - 1 + hold > provider_cap:
        if days > 1:
            plan = "per_day_tranche"
        else:
            hold = provider_cap
    if hold > provider_cap:
        hold = provider_cap
    commission = 0
    fee = int(await value("PLATFORM_FEE_BPS"))
    if fee != 0:
        raise Conflict(details={"reason": "nonzero_platform_fee_requires_approved_policy"})
    gateway = getattr(settings, "gateway_fee_payer", "platform")
    if hasattr(gateway, "value"):
        gateway = gateway.value
    if gateway not in {None, "platform"}:
        raise Conflict(details={"reason": "gateway_fee_must_be_platform_funded"})
    return {
        "financial_terms_version": 1,
        "funding_plan_effective": plan,
        "worker_commission_bps": commission,
        "platform_fee_bps": fee,
        "platform_fee_payer": await value("PLATFORM_FEE_PAYER"),
        "gateway_fee_payer": gateway or "platform",
        "gateway_fee_budget_paise": 0,
        "funding_window_seconds": int(await value("FUNDING_WINDOW_SECONDS")),
        "funding_cutoff_before_start_seconds": int(
            await value("FUNDING_CUTOFF_BEFORE_START_SECONDS")
        ),
        "order_ttl_seconds": int(await value("TRANCHE_ORDER_TTL_SECONDS")),
        "hold_buffer_days": hold,
        "provider_max_hold_days": provider_cap,
        "minimum_dispute_seconds": minimum,
        "cancel_free_window_hours": int(await value("CANCEL_FREE_WINDOW_HOURS")),
        "cancel_late_comp_pct": int(await value("CANCEL_LATE_COMP_PCT")),
        "cancel_after_arrival_pct": int(await value("CANCEL_AFTER_ARRIVAL_PCT")),
        "next_day_funding_target": await value("FUND_NEXT_DAY_BY"),
        "next_day_reminder_18": await value("NEXT_DAY_FUNDING_REMINDER_18"),
        "next_day_reminder_1930": await value("NEXT_DAY_FUNDING_REMINDER_1930"),
        "hold_warning_seconds": 86400,
    }


def validate_terms(offer: dict[str, Any]) -> None:
    if not FINANCIAL_KEYS.issubset(offer):
        raise Conflict(
            details={
                "reason": "legacy_financial_terms_missing",
                "action": "fresh_offer_and_consent_required",
            }
        )
    if (
        offer.get("financial_terms_version") != 1
        or offer.get("worker_commission_bps") != 0
        or offer.get("platform_fee_bps") != 0
        or offer.get("gateway_fee_payer") != "platform"
    ):
        raise Conflict(details={"reason": "unsupported_financial_terms"})


def funding_deadline(
    accepted_at: dt.datetime, first_shift: dt.datetime, terms: dict[str, Any]
) -> dt.datetime:
    return min(
        accepted_at + dt.timedelta(seconds=int(terms["funding_window_seconds"])),
        first_shift - dt.timedelta(minutes=15),
    )


def hold_until(end: dt.datetime, days: int) -> dt.datetime:
    return end + dt.timedelta(days=days)
