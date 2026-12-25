"""Allowlisted, privacy-safe payment request and response schemas."""

from __future__ import annotations

import re
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PayoutAccountStart(StrictModel):
    payout_type: Literal["upi", "bank"]
    masked_identifier: str = Field(min_length=4, max_length=64)

    @field_validator("masked_identifier")
    @classmethod
    def only_masked(cls, value: str) -> str:
        if not re.fullmatch(r"(?:\*|•|x|X){2,60}[A-Za-z0-9]{2,4}", value):
            raise ValueError("identifier must contain only a mask and its final 2-4 characters")
        return value


class ExternalDeclarationCreate(StrictModel):
    amount_paise: int = Field(gt=0, le=10**11)
    method: Literal["CASH", "EXTERNAL_UPI", "OTHER"]
    masked_reference: str | None = Field(default=None, max_length=64)

    @field_validator("masked_reference")
    @classmethod
    def reference_must_be_masked(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"(?:\*|•|x|X){2,60}[A-Za-z0-9]{2,4}", value):
            raise ValueError("reference must be masked")
        return value


class ExternalDeclarationResponse(StrictModel):
    decision: Literal["confirm", "contest"]


class PaymentListItem(BaseModel):
    id: uuid.UUID
    kind: str
    status: str
    amount_paise: int
    currency: Literal["INR"]
    created_at: str


class TopupCreate(StrictModel):
    work_day_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    amount_paise: int = Field(gt=0, le=10**11)
    occurrence: str = Field(min_length=1, max_length=154)

    @field_validator("session_id")
    @classmethod
    def exactly_one(cls, value: uuid.UUID | None, info: Any) -> uuid.UUID | None:
        if (info.data.get("work_day_id") is None) == (value is None):
            raise ValueError("exactly one work unit is required")
        return value


class ManualFinancial(StrictModel):
    kind: Literal["release", "refund"]
    amount_paise: int = Field(gt=0, le=10**11)
    reason: str = Field(min_length=3, max_length=200)


class FinancialRetry(StrictModel):
    reason: str = Field(min_length=3, max_length=200)


class MockPaymentScenario(StrictModel):
    scenario: Literal[
        "success",
        "reject",
        "timeout_before_submit",
        "timeout_uncertain",
        "success_lost_response",
        "conflict",
        "unsupported",
    ]
