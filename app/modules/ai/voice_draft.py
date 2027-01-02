"""Deterministic checks that turn an extracted voice/text job description into a reviewable draft.

Batch 19C-3 (Part I I3 "Backend checks after the model answers"). This module is pure:
no database, no provider, no job creation. Its output is advisory. Only the employer's
explicit submission through the normal ``POST /jobs`` flow can create a job.

Rules enforced here:
- Extraction output is untrusted. Unknown keys, wrong types, bool-as-number and
  non-finite numbers are rejected (``invalid``), never repaired by guessing.
- Money is integer paise. Rupee amounts from the model are converted with ``Decimal`` and
  must be whole paise. No hourly-to-daily or total-to-per-worker conversion is ever made.
- Daily and hourly terms are never mixed. Contradictory wage bases require review.
- Dates are relative to the injected reference instant in Asia/Kolkata. No wall-clock
  fallback. Past or inverted dates are flagged, never moved into the future.
- A time the model marks as uncertain is not accepted as an exact time.
- Overnight shifts are not supported (Part M1). Missing shift ends are missing, not guessed.
- Headcount above one returns a warning. The draft is still produced for one worker.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.modules.ai.pricing import IST

MAX_WAGE_RUPEES: Final = Decimal("1000000")
MAX_HOURS: Final = Decimal("24")
_TIME_RE: Final = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
_DATE_RE: Final = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_CONTROL_RE: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TEXT_CAP: Final = 2000


class Status(StrEnum):
    DRAFT = "draft"
    REVIEW_REQUIRED = "review_required"
    INVALID = "invalid"


class Flag(StrEnum):
    ONE_WORKER_PER_JOB = "one_worker_per_job"
    INVALID_WAGE = "invalid_wage"
    CONTRADICTORY_WAGE_BASIS = "contradictory_wage_basis"
    PAST_START_DATE = "past_start_date"
    END_BEFORE_START = "end_before_start"
    MISSING_REQUIRED = "missing_required"
    UNCERTAIN_TIME_DROPPED = "uncertain_time_dropped"
    HOURS_EXCEED_DAY = "hours_exceed_day"
    INVALID_DATE = "invalid_date"
    INVALID_TIME = "invalid_time"


class Extraction(BaseModel):
    """The structured object the model returns (Part I I3). Any other key is rejected."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    trade_text: str | None = None
    job_type: Literal["per_day", "per_hour"] | None = None
    start_date: str | None = None
    end_date: str | None = None
    start_time: str | None = None
    workers_needed: int | None = None
    wage_per_day_rupees: Any = None
    rate_per_hour_rupees: Any = None
    max_hours: Any = None
    description: str | None = None
    language_detected: Literal["or", "hi", "en", "mixed"] | None = None
    missing_fields: list[str] = Field(default_factory=list, max_length=30)
    uncertain_fields: list[str] = Field(default_factory=list, max_length=30)
    confidence: Any = None


class VoiceDraft(BaseModel):
    """Reviewable draft. Fields mirror the job contract; IDs are resolved elsewhere."""

    model_config = ConfigDict(extra="forbid")

    status: Status
    title: str | None = None
    trade_text: str | None = None
    job_type: Literal["per_day", "per_hour"] | None = None
    start_date: dt.date | None = None
    end_date: dt.date | None = None
    start_time: dt.time | None = None
    wage_per_day_paise: int | None = None
    rate_per_hour_paise: int | None = None
    max_hours: str | None = None
    description: str | None = None
    workers_needed: Literal[1] = 1
    missing_fields: list[str] = Field(default_factory=list)
    uncertain_fields: list[str] = Field(default_factory=list)
    warnings: list[Flag] = Field(default_factory=list)
    reference_date: dt.date


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = _CONTROL_RE.sub("", value).strip()
    return cleaned[:_TEXT_CAP] or None


def _rupees_to_paise(value: Any) -> int | None:
    """Exact rupee-to-paise conversion. ``None`` means absent; invalid input raises."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError("amount must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("amount must be finite")
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("amount is not a number") from exc
    if amount <= 0 or amount > MAX_WAGE_RUPEES:
        raise ValueError("amount out of range")
    paise = amount * 100
    if paise != paise.to_integral_value(rounding=ROUND_DOWN):
        raise ValueError("amount has a fraction of a paisa")
    return int(paise)


def _hours(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError("hours must be a number")
    try:
        hours = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("hours is not a number") from exc
    if not hours.is_finite() or hours <= 0 or hours > MAX_HOURS:
        raise ValueError("hours out of range")
    if hours != hours.quantize(Decimal("0.1")):
        raise ValueError("hours must have at most one decimal place")
    return hours


def _date(value: str | None) -> dt.date | None:
    if value is None:
        return None
    if not _DATE_RE.match(value):
        raise ValueError("date must be YYYY-MM-DD")
    return dt.date.fromisoformat(value)


def _time(value: str | None) -> dt.time | None:
    if value is None:
        return None
    if not _TIME_RE.match(value):
        raise ValueError("time must be HH:MM")
    return dt.time.fromisoformat(value)


def _reference_date(now: dt.datetime) -> dt.date:
    if now.tzinfo is None:
        raise ValueError("reference instant must be timezone-aware")
    return now.astimezone(IST).date()


def build_draft(extraction: Extraction, *, now: dt.datetime, wage_sanity_paise: int) -> VoiceDraft:
    """Apply the I3 backend checks to one extraction. ``now`` is the logical parse instant."""
    reference = _reference_date(now)
    warnings: list[Flag] = []
    missing = list(dict.fromkeys(_clean_name(n) for n in extraction.missing_fields))
    uncertain = list(dict.fromkeys(_clean_name(n) for n in extraction.uncertain_fields))

    def invalid(reason: Flag) -> VoiceDraft:
        return VoiceDraft(status=Status.INVALID, warnings=[reason], reference_date=reference)

    try:
        start_date = _date(extraction.start_date)
        end_date = _date(extraction.end_date)
    except ValueError:
        return invalid(Flag.INVALID_DATE)
    try:
        start_time = _time(extraction.start_time)
    except ValueError:
        return invalid(Flag.INVALID_TIME)

    if start_time is not None and "start_time" in uncertain:
        # An ambiguous expression ("tomorrow morning") never fixes an exact time.
        start_time = None
        warnings.append(Flag.UNCERTAIN_TIME_DROPPED)
        missing.append("start_time")

    try:
        daily = _rupees_to_paise(extraction.wage_per_day_rupees)
        hourly = _rupees_to_paise(extraction.rate_per_hour_rupees)
        hours = _hours(extraction.max_hours)
    except ValueError:
        return invalid(Flag.INVALID_WAGE)

    job_type = extraction.job_type
    if daily is not None and hourly is not None:
        warnings.append(Flag.CONTRADICTORY_WAGE_BASIS)
        uncertain.append("wage")
        daily = hourly = None
        job_type = None
    elif job_type == "per_day" and hourly is not None:
        warnings.append(Flag.CONTRADICTORY_WAGE_BASIS)
        hourly = None
    elif job_type == "per_hour" and daily is not None:
        warnings.append(Flag.CONTRADICTORY_WAGE_BASIS)
        daily = None
    if daily is not None and daily > wage_sanity_paise:
        warnings.append(Flag.INVALID_WAGE)
        daily = None
    if hourly is not None and hourly > wage_sanity_paise:
        warnings.append(Flag.INVALID_WAGE)
        hourly = None

    if job_type is None:
        if daily is not None:
            job_type = "per_day"
        elif hourly is not None:
            job_type = "per_hour"

    if job_type == "per_day":
        if daily is None:
            missing.append("wage_per_day_rupees")
        if hours is not None:
            warnings.append(Flag.CONTRADICTORY_WAGE_BASIS)
            hours = None
    elif job_type == "per_hour":
        if hourly is None:
            missing.append("rate_per_hour_rupees")
        if hours is None:
            missing.append("max_hours")

    if end_date is None:
        missing.append("end_date")
    if start_date is None:
        missing.append("start_date")
    elif start_date < reference:
        warnings.append(Flag.PAST_START_DATE)
    if start_date is not None and end_date is not None and end_date < start_date:
        warnings.append(Flag.END_BEFORE_START)
    if start_time is None:
        missing.append("start_time")
    if (
        job_type == "per_hour"
        and hours is not None
        and start_time is not None
        and dt.datetime.combine(dt.date(2000, 1, 1), start_time) + dt.timedelta(hours=float(hours))
        > dt.datetime(2000, 1, 2)
    ):
        warnings.append(Flag.HOURS_EXCEED_DAY)

    if extraction.workers_needed is not None and extraction.workers_needed > 1:
        warnings.append(Flag.ONE_WORKER_PER_JOB)

    blocking = {
        Flag.CONTRADICTORY_WAGE_BASIS,
        Flag.INVALID_WAGE,
        Flag.PAST_START_DATE,
        Flag.END_BEFORE_START,
        Flag.HOURS_EXCEED_DAY,
    }
    review = bool(set(warnings) & blocking) or bool(uncertain) or bool(missing)
    if extraction.language_detected in (None, "mixed"):
        # Mismatch or uncertain language keeps the review_required behaviour (Part I, language).
        review = True
    status = Status.REVIEW_REQUIRED if review else Status.DRAFT

    return VoiceDraft(
        status=status,
        title=_clean_text(extraction.title),
        trade_text=_clean_text(extraction.trade_text),
        job_type=job_type,
        start_date=start_date,
        end_date=end_date,
        start_time=start_time,
        wage_per_day_paise=daily,
        rate_per_hour_paise=hourly,
        max_hours=str(hours) if hours is not None else None,
        description=_clean_text(extraction.description),
        missing_fields=list(dict.fromkeys(missing)),
        uncertain_fields=list(dict.fromkeys(uncertain)),
        warnings=list(dict.fromkeys(warnings)),
        reference_date=reference,
    )


def _clean_name(name: str) -> str:
    return _CONTROL_RE.sub("", str(name))[:64]


def parse_extraction(payload: dict[str, Any]) -> Extraction | None:
    """Strict parse of the model's JSON object. Returns ``None`` for any invalid shape."""
    try:
        return Extraction.model_validate(payload)
    except ValidationError:
        return None
