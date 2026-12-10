"""Bounded request contracts for Prompt 10 job management.

Structural validation lives here (shape, types, lengths, cross-field
consistency that needs no configuration). Configuration-dependent bounds
(``MAX_JOB_SPAN_DAYS``, ``WAGE_SANITY_MAX_PAISE_PER_DAY``) and every
reference-data lookup happen in the service inside the transaction, because a
cached or client-supplied limit must never decide a wage.

Money is integer paise everywhere. ``max_hours`` mirrors the existing
``numeric(4,1)`` column and is a duration, not money, so ``Decimal`` is correct
there and floats are never used.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

TITLE_MIN = 5
TITLE_MAX = 100
DESCRIPTION_MIN = 10
DESCRIPTION_MAX = 2000
ADDRESS_MIN = 5
ADDRESS_MAX = 500
PINCODE_PATTERN = r"^[0-9]{6}$"

JobTypeLiteral = Literal["per_day", "per_hour"]
FundingPlanLiteral = Literal["full_upfront", "per_day_tranche"]

MaxHours = Annotated[Decimal, Field(gt=0, le=24, decimal_places=1)]


class ReasonCode(enum.StrEnum):
    """Allowlisted, message-safe cancellation reasons.

    A free-text reason would end up in durable history and notification metadata;
    a code keeps that bounded and translatable. ``OTHER`` is the only escape
    hatch and still carries no free text into history.
    """

    NO_LONGER_NEEDED = "no_longer_needed"
    PLANS_CHANGED = "plans_changed"
    FOUND_WORKER_ELSEWHERE = "found_worker_elsewhere"
    ENTERED_IN_ERROR = "entered_in_error"
    OTHER = "other"


class StrictBody(BaseModel):
    """Reject unknown fields instead of silently ignoring a client override."""

    model_config = ConfigDict(extra="forbid")


def _check_pay_fields(
    *,
    job_type: str,
    wage_per_day_paise: int | None,
    rate_per_hour_paise: int | None,
    max_hours: Decimal | None,
) -> None:
    """Daily and hourly terms are mutually exclusive (existing schema contract)."""
    if job_type == "per_day":
        if wage_per_day_paise is None or rate_per_hour_paise is not None or max_hours is not None:
            raise ValueError("per_day jobs require wage_per_day_paise and no hourly terms")
        if wage_per_day_paise <= 0:
            raise ValueError("wage_per_day_paise must be positive integer paise")
    else:
        if rate_per_hour_paise is None or wage_per_day_paise is not None:
            raise ValueError("per_hour jobs require rate_per_hour_paise only")
        if rate_per_hour_paise <= 0:
            raise ValueError("rate_per_hour_paise must be positive integer paise")
        if max_hours is None or max_hours <= 0:
            raise ValueError("per_hour jobs require max_hours")


def _check_shift(start_time: dt.time, shift_end_time: dt.time) -> None:
    """No overnight shifts in the initial release (owner decision 7)."""
    if shift_end_time <= start_time:
        raise ValueError("shift_end_time must be later than start_time on the same local day")


class JobCreate(StrictBody):
    """Everything an employer supplies to publish a job.

    Deliberately absent: ``status``, ``code``, ``employer_id``,
    ``employer_profile_id``, ``is_hidden``, ``version`` and any assessment
    criterion. Those are server-derived or owned by a later prompt.
    """

    title: str = Field(min_length=TITLE_MIN, max_length=TITLE_MAX, pattern=r"\S")
    description: str = Field(min_length=DESCRIPTION_MIN, max_length=DESCRIPTION_MAX)
    trade_id: uuid.UUID
    job_type: JobTypeLiteral
    start_date: dt.date
    end_date: dt.date
    start_time: dt.time
    shift_end_time: dt.time
    wage_per_day_paise: int | None = Field(default=None, ge=1, le=10**9)
    rate_per_hour_paise: int | None = Field(default=None, ge=1, le=10**9)
    max_hours: MaxHours | None = None
    state_id: uuid.UUID
    district_id: uuid.UUID
    block_id: uuid.UUID
    address_text: str = Field(min_length=ADDRESS_MIN, max_length=ADDRESS_MAX, pattern=r"\S")
    pincode: str | None = Field(default=None, pattern=PINCODE_PATTERN)
    funding_plan: FundingPlanLiteral = "full_upfront"

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _check_pay_fields(
            job_type=self.job_type,
            wage_per_day_paise=self.wage_per_day_paise,
            rate_per_hour_paise=self.rate_per_hour_paise,
            max_hours=self.max_hours,
        )
        _check_shift(self.start_time, self.shift_end_time)
        if self.end_date < self.start_date:
            raise ValueError("end_date must not be earlier than start_date")
        return self


class JobPatch(StrictBody):
    """Partial edit of an ``OPEN`` job with optimistic concurrency."""

    expected_version: int = Field(ge=1)
    title: str | None = Field(
        default=None, min_length=TITLE_MIN, max_length=TITLE_MAX, pattern=r"\S"
    )
    description: str | None = Field(
        default=None, min_length=DESCRIPTION_MIN, max_length=DESCRIPTION_MAX
    )
    trade_id: uuid.UUID | None = None
    #: ``job_type`` is deliberately **not** editable: switching between daily
    #: and hourly terms after publication would rewrite the shape of an
    #: advertisement other people may already have read. ``extra="forbid"``
    #: turns an attempt into a clean 422 instead of a silent no-op.
    start_date: dt.date | None = None
    end_date: dt.date | None = None
    start_time: dt.time | None = None
    shift_end_time: dt.time | None = None
    wage_per_day_paise: int | None = Field(default=None, ge=1, le=10**9)
    rate_per_hour_paise: int | None = Field(default=None, ge=1, le=10**9)
    max_hours: MaxHours | None = None
    state_id: uuid.UUID | None = None
    district_id: uuid.UUID | None = None
    block_id: uuid.UUID | None = None
    address_text: str | None = Field(
        default=None, min_length=ADDRESS_MIN, max_length=ADDRESS_MAX, pattern=r"\S"
    )
    pincode: str | None = Field(default=None, pattern=PINCODE_PATTERN)
    funding_plan: FundingPlanLiteral | None = None


class JobCancel(StrictBody):
    """Cancellation carries a bounded reason code, never free-form policy."""

    reason_code: ReasonCode
    note: str | None = Field(default=None, max_length=200, pattern=r"\S")


__all__ = [
    "ADDRESS_MAX",
    "ADDRESS_MIN",
    "DESCRIPTION_MAX",
    "DESCRIPTION_MIN",
    "TITLE_MAX",
    "TITLE_MIN",
    "JobCancel",
    "JobCreate",
    "JobPatch",
    "ReasonCode",
    "StrictBody",
]
