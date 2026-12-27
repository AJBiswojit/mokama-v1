"""Allowlisted request schemas for the Prompt 15 daily-work endpoints.

Coordinates are accepted only as transient arrival inputs: they are validated
here, used to derive a rounded distance when the location check is enabled,
and never persisted (Part M M5 / owner decision C2).
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from app.modules.payments.schemas import StrictModel


class ArriveRequest(StrictModel):
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)

    @model_validator(mode="after")
    def coordinates_come_in_pairs(self) -> ArriveRequest:
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("latitude and longitude must be supplied together")
        return self


class ApproveRequest(StrictModel):
    bonus_paise: int = Field(default=0, ge=0, le=10**11)


class MarkAbsentRequest(StrictModel):
    """Employment-side statement that the worker notified absence in advance."""


class EarlyFinishRequestCreate(StrictModel):
    """Worker asks to finish early inside the finish window (M5)."""


class RespondEarlyFinishRequest(StrictModel):
    """The decision travels in the path (accept/reject), never in the body."""


class ReportNoShowRequest(StrictModel):
    """Employer early report; evidence only until the binding cutoff (M5)."""


class WageProposalCreate(StrictModel):
    kind: Literal["reduce", "bonus"]
    amount_paise: int = Field(gt=0, le=10**11)
    reason: str | None = Field(default=None, max_length=500)


class RespondProposalRequest(StrictModel):
    """The decision travels in the path (accept/reject), never in the body."""


class NoShowDecisionRequest(StrictModel):
    decision: Literal["reopen", "cancel"]


class HourlyApproveRequest(StrictModel):
    approved_minutes: int | None = Field(default=None, ge=0, le=24 * 60 * 7)
    bonus_paise: int = Field(default=0, ge=0, le=10**11)


class HourlyWageProposalCreate(StrictModel):
    kind: Literal["reduce", "bonus"]
    proposed_minutes: int | None = Field(default=None, ge=0, le=24 * 60 * 7)
    amount_paise: int = Field(gt=0, le=10**11)
    reason: str = Field(min_length=1, max_length=500)
