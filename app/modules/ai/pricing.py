"""Price versions for AI provider usage (Prompt 19, owner-approved).

Money is exact integer micro-INR (1 INR = 1,000,000 micro-INR). Rates are stored per one
million tokens, per 1,000 characters, or per minute, so that every published rate is an
integer even when the per-token value is fractional (for example ₹0.25 per million cached
input tokens is 250,000 micro-INR per million tokens, never rounded to zero).

Admission uses conservative ceilings: a reservation never under-estimates provider cost.

Internal safety boundary (not a Sarvam-supplied timezone claim): an introductory price is
admissible from ``effective_from`` (inclusive) to ``expires_at`` (exclusive). The Sarvam-105B
introductory cutoff is ``2027-01-01T00:00:00+05:30`` as chosen by MoKama policy.

Verification age (owner decision D-19-J): every price is stale at the start (00:00 IST) of the
90th calendar day after ``verified_on``. The effective end of a version is the earliest of its
explicit ``expires_at``, that stale instant, and any operator closure recorded in
``ai_price_closures`` (a closure can only shorten a window, never extend it).

This module is pure: it takes the current time as an argument and never reads a clock, never
touches the database and never calls a provider.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum

MICRO_INR_PER_INR = 1_000_000
IST = dt.timezone(dt.timedelta(hours=5, minutes=30), name="Asia/Kolkata")

# Owner-approved maximum verification age (D-19-J), in calendar days in IST.
PRICE_MAX_VERIFICATION_AGE_DAYS = 90


def stale_at(verified_on: dt.date) -> dt.datetime:
    """The instant a verified price stops being admissible: 00:00 IST, 90 calendar days later."""
    day = verified_on + dt.timedelta(days=PRICE_MAX_VERIFICATION_AGE_DAYS)
    return dt.datetime.combine(day, dt.time(0, 0, 0), tzinfo=IST)


# Sarvam-105B introductory pricing, verified 2026-12-29 (see docs/ai/SARVAM_PROVIDER_CONTRACT.md).
SARVAM_105B_INTRO_EXPIRES_AT = dt.datetime(2027, 1, 1, 0, 0, 0, tzinfo=IST)
SARVAM_105B_INTRO_EFFECTIVE_FROM = dt.datetime(2026, 12, 29, 0, 0, 0, tzinfo=IST)


class PricingError(Exception):
    """Base class: expenditure-bearing admission must fail closed on any of these."""


class PriceUnavailableError(PricingError):
    """No admissible verified price version exists for the requested usage."""


class PriceConflictError(PricingError):
    """More than one admissible version matches; ambiguity fails closed."""


class PriceVersionInvalidError(PricingError):
    """A price version record is malformed."""


class Feature(StrEnum):
    STT = "stt"
    TTS = "tts"
    JOB_PARSE = "job_parse"
    DISPUTE_SUMMARY = "dispute_summary"


class BillingUnit(StrEnum):
    PER_MINUTE = "per_minute"  # STT, billed per second, ceiling applied
    PER_THOUSAND_CHARS = "per_1000_chars"  # TTS, nearest character billed, exact here
    PER_MILLION_TOKENS = "per_million_tokens"  # LLM input, cached input, output


@dataclass(frozen=True, slots=True)
class PriceVersion:
    """One immutable, verified price version.

    Rates are integer micro-INR in the unit named by ``billing_unit``. Components that do
    not apply to a unit are ``None``. ``verified_on`` and ``source_url`` are mandatory: a
    price without provenance is never admissible.
    """

    version_id: str
    provider: str
    model: str
    feature: Feature
    billing_unit: BillingUnit
    currency: str
    effective_from: dt.datetime
    expires_at: dt.datetime | None
    verified_on: dt.date
    source_url: str
    input_rate_micro_inr: int | None = None
    cached_input_rate_micro_inr: int | None = None
    output_rate_micro_inr: int | None = None
    rate_micro_inr: int | None = None
    # Earliest operator closure (replacement or suspension) loaded from ``ai_price_closures``.
    # It can only shorten the window. It is never part of the version's stored identity.
    effective_until: dt.datetime | None = None

    def __post_init__(self) -> None:
        if not self.version_id or not self.provider or not self.model:
            raise PriceVersionInvalidError("identity_required")
        if self.currency != "INR":
            raise PriceVersionInvalidError("currency_must_be_inr")
        if not self.source_url.startswith("https://"):
            raise PriceVersionInvalidError("source_url_must_be_https")
        if self.effective_from.tzinfo is None:
            raise PriceVersionInvalidError("effective_from_must_be_aware")
        if self.expires_at is not None:
            if self.expires_at.tzinfo is None:
                raise PriceVersionInvalidError("expires_at_must_be_aware")
            if self.expires_at <= self.effective_from:
                raise PriceVersionInvalidError("expiry_not_after_effective")
        if self.effective_until is not None:
            if self.effective_until.tzinfo is None:
                raise PriceVersionInvalidError("closure_must_be_aware")
            if self.effective_until <= self.effective_from:
                raise PriceVersionInvalidError("closure_not_after_effective")
        for name in (
            "input_rate_micro_inr",
            "cached_input_rate_micro_inr",
            "output_rate_micro_inr",
            "rate_micro_inr",
        ):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise PriceVersionInvalidError(f"{name}_must_be_nonnegative_int")
        if self.billing_unit is BillingUnit.PER_MILLION_TOKENS:
            if self.input_rate_micro_inr is None or self.output_rate_micro_inr is None:
                raise PriceVersionInvalidError("token_rates_required")
            if self.cached_input_rate_micro_inr is None:
                raise PriceVersionInvalidError("cached_rate_required_not_zero_by_default")
        elif self.rate_micro_inr is None:
            raise PriceVersionInvalidError("rate_required")

    def effective_end(self) -> dt.datetime:
        """The exclusive end of the admissible window: the earliest of expiry, stale, closure."""
        ends = [stale_at(self.verified_on)]
        if self.expires_at is not None:
            ends.append(self.expires_at)
        if self.effective_until is not None:
            ends.append(self.effective_until)
        return min(ends)

    def is_admissible(self, at: dt.datetime) -> bool:
        """True only inside [effective_from, effective_end). Naive datetimes are refused.

        A version verified after ``at`` (in IST) is never admissible at ``at``.
        """
        if at.tzinfo is None:
            raise PriceVersionInvalidError("clock_value_must_be_aware")
        if at < self.effective_from:
            return False
        if at.astimezone(IST).date() < self.verified_on:
            return False
        return at < self.effective_end()


def require_admissible(version: PriceVersion, at: dt.datetime) -> PriceVersion:
    """Fail closed unless the version is admissible at ``at``."""
    if not version.is_admissible(at):
        raise PriceUnavailableError("price_version_not_admissible")
    return version


def select_admissible(
    versions: list[PriceVersion],
    *,
    provider: str,
    model: str,
    feature: Feature,
    at: dt.datetime,
) -> PriceVersion:
    """Exactly one admissible version for the usage, or fail closed."""
    matches = [
        v
        for v in versions
        if v.provider == provider
        and v.model == model
        and v.feature is feature
        and v.is_admissible(at)
    ]
    if not matches:
        raise PriceUnavailableError("no_admissible_price_version")
    if len(matches) > 1:
        raise PriceConflictError("overlapping_price_versions")
    return matches[0]


def ceil_div(numerator: int, denominator: int) -> int:
    if numerator < 0 or denominator <= 0:
        raise PriceVersionInvalidError("ceil_div_domain")
    return -(-numerator // denominator)


def llm_cost_micro_inr(
    version: PriceVersion,
    *,
    input_tokens: int,
    cached_input_tokens: int,
    output_tokens: int,
) -> int:
    """Conservative LLM cost: a single ceiling over the exact aggregate.

    cost = ceil((input * in_rate + cached * cached_rate + output * out_rate) / 1,000,000)
    Cached tokens are charged at the verified cached rate, never zero, and no cached discount
    is assumed beyond what the caller reports.
    """
    if version.billing_unit is not BillingUnit.PER_MILLION_TOKENS:
        raise PriceVersionInvalidError("not_a_token_price")
    for value in (input_tokens, cached_input_tokens, output_tokens):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise PriceVersionInvalidError("token_counts_must_be_nonnegative_int")
    if cached_input_tokens > input_tokens:
        raise PriceVersionInvalidError("cached_exceeds_input")
    assert version.input_rate_micro_inr is not None
    assert version.cached_input_rate_micro_inr is not None
    assert version.output_rate_micro_inr is not None
    fresh = input_tokens - cached_input_tokens
    total = (
        fresh * version.input_rate_micro_inr
        + cached_input_tokens * version.cached_input_rate_micro_inr
        + output_tokens * version.output_rate_micro_inr
    )
    return ceil_div(total, 1_000_000)


def stt_cost_micro_inr(version: PriceVersion, *, billed_seconds: int) -> int:
    """STT is billed per second; the per-minute rate converts with a ceiling."""
    if version.billing_unit is not BillingUnit.PER_MINUTE or version.rate_micro_inr is None:
        raise PriceVersionInvalidError("not_a_per_minute_price")
    if (
        isinstance(billed_seconds, bool)
        or not isinstance(billed_seconds, int)
        or billed_seconds < 0
    ):
        raise PriceVersionInvalidError("seconds_must_be_nonnegative_int")
    return ceil_div(billed_seconds * version.rate_micro_inr, 60)


def tts_cost_micro_inr(version: PriceVersion, *, characters: int) -> int:
    """TTS is billed per 1,000 characters; characters are exact integers, cost is exact."""
    if version.billing_unit is not BillingUnit.PER_THOUSAND_CHARS or version.rate_micro_inr is None:
        raise PriceVersionInvalidError("not_a_per_thousand_chars_price")
    if isinstance(characters, bool) or not isinstance(characters, int) or characters < 0:
        raise PriceVersionInvalidError("characters_must_be_nonnegative_int")
    return ceil_div(characters * version.rate_micro_inr, 1000)


def ist_month_key(at: dt.datetime) -> str:
    """Budget period key in Asia/Kolkata, e.g. ``2026-12``. Naive datetimes are refused."""
    if at.tzinfo is None:
        raise PriceVersionInvalidError("clock_value_must_be_aware")
    local = at.astimezone(IST)
    return f"{local.year:04d}-{local.month:02d}"


def sarvam_105b_intro_versions(*, verified_on: dt.date) -> list[PriceVersion]:
    """The verified introductory Sarvam-105B versions, one per LLM feature.

    The same model serves job parsing and dispute summaries; each feature keeps its own
    immutable version so that budgets and historical usage stay attributable.
    """
    return [
        PriceVersion(
            version_id=f"sarvam-105b-intro-2026-12-{feature.value}",
            provider="sarvam",
            model="sarvam-105b",
            feature=feature,
            billing_unit=BillingUnit.PER_MILLION_TOKENS,
            currency="INR",
            effective_from=SARVAM_105B_INTRO_EFFECTIVE_FROM,
            expires_at=SARVAM_105B_INTRO_EXPIRES_AT,
            verified_on=verified_on,
            source_url="https://docs.sarvam.ai/api/getting-started/pricing",
            input_rate_micro_inr=10_000_000,  # ₹10 per 1M input tokens
            cached_input_rate_micro_inr=250_000,  # ₹0.25 per 1M cached input tokens
            output_rate_micro_inr=25_000_000,  # ₹25 per 1M output tokens
        )
        for feature in (Feature.JOB_PARSE, Feature.DISPUTE_SUMMARY)
    ]


# Sarvam Saaras v4 speech-to-text, pay-as-you-go REST rate, verified 2026-12-29 at
# https://docs.sarvam.ai/api/getting-started/pricing: "Speech to Text (REST, realtime streaming,
# batch)" ₹0.49 per minute, "Priced per minute, billed per second." The pay-as-you-go rate is the
# highest published tier, so it is the conservative choice. Pilot plan tiers are not assumed.
# No expiry is published for this rate, so none is invented. It is independent of the LLM
# introductory window, which never applies to speech.
STT_RATE_MICRO_INR_PER_MINUTE = 490_000
STT_EFFECTIVE_FROM = dt.datetime(2026, 12, 29, 0, 0, 0, tzinfo=IST)


def sarvam_saaras_v4_stt_versions(*, verified_on: dt.date) -> list[PriceVersion]:
    """The verified pay-as-you-go speech-to-text version for ``saaras:v4``.

    Rounding is a MoKama policy, not a provider rule: the per-second charge is a ceiling over
    ``seconds * rate / 60``. Example: 1 s = 8,167 micro-INR; 10 s = 81,667; 30 s = 245,000.
    """
    return [
        PriceVersion(
            version_id="sarvam-saaras-v4-stt-payg-2026-12",
            provider="sarvam",
            model="saaras:v4",
            feature=Feature.STT,
            billing_unit=BillingUnit.PER_MINUTE,
            currency="INR",
            effective_from=STT_EFFECTIVE_FROM,
            expires_at=None,
            verified_on=verified_on,
            source_url="https://docs.sarvam.ai/api/getting-started/pricing",
            rate_micro_inr=STT_RATE_MICRO_INR_PER_MINUTE,
        )
    ]


TTS_RATE_MICRO_INR_PER_1000_CHARS = 3_000_000  # ₹3.00 per 1,000 characters, pay-as-you-go
TTS_EFFECTIVE_FROM = dt.datetime(2026, 12, 29, 0, 0, 0, tzinfo=IST)


def sarvam_bulbul_v3_tts_versions(*, verified_on: dt.date) -> list[PriceVersion]:
    """The verified pay-as-you-go text-to-speech version for ``bulbul:v3``.

    Source: the Sarvam pricing page (Text to speech, pay-as-you-go, per 1,000 characters, rounded to
    the nearest character). No introductory pricing and no provider expiry are published, so
    ``expires_at`` is ``None``. The D-19-J verification policy applies through ``verified_on``.
    Exact accounting: 1 character costs 3,000 micro-INR.
    """
    return [
        PriceVersion(
            version_id="sarvam-bulbul-v3-tts-payg-2026-12",
            provider="sarvam",
            model="bulbul:v3",
            feature=Feature.TTS,
            billing_unit=BillingUnit.PER_THOUSAND_CHARS,
            currency="INR",
            effective_from=TTS_EFFECTIVE_FROM,
            expires_at=None,
            verified_on=verified_on,
            source_url="https://docs.sarvam.ai/api/getting-started/pricing",
            rate_micro_inr=TTS_RATE_MICRO_INR_PER_1000_CHARS,
        )
    ]


# Simulated pilot budget, in micro-INR. Actual authorized provider expenditure is ₹0.
MONTHLY_BUDGET_MICRO_INR = 2_000 * MICRO_INR_PER_INR
FEATURE_BUDGET_MICRO_INR: dict[Feature, int] = {
    Feature.STT: 700 * MICRO_INR_PER_INR,
    Feature.TTS: 800 * MICRO_INR_PER_INR,
    Feature.JOB_PARSE: 300 * MICRO_INR_PER_INR,
    Feature.DISPUTE_SUMMARY: 200 * MICRO_INR_PER_INR,
}
