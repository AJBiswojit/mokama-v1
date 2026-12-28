"""Typed request contracts for the Prompt 17 disputes API."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

DescriptionText = Field(min_length=20, max_length=2000)
MessageText = Field(min_length=1, max_length=2000)


class DisputeRaise(BaseModel):
    model_config = ConfigDict(extra="forbid")

    unit_type: Literal["work_day", "session"]
    unit_id: uuid.UUID
    kind: Literal["FINANCIAL", "COMPLAINT"]
    category: Literal[
        "non_payment", "wrong_amount", "no_show_claim", "work_quality", "conduct", "other"
    ]
    description: str = DescriptionText


class DisputeMessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = MessageText


class DisputeEvidenceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: uuid.UUID
    note: str | None = Field(default=None, max_length=500)


class AdminAssign(BaseModel):
    model_config = ConfigDict(extra="forbid")

    admin_id: uuid.UUID | None = None


class AdminMessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = MessageText


class AdminDecide(BaseModel):
    """Maker payload for an adjudication decision (OD-2/OD-3/OD-9).

    ``split_worker_pct`` is required for SPLIT and ``neutral_worker_pct`` for
    NEUTRAL when money is adjudicable; the service enforces the decision
    coherence matrix. ``fault_attributed_to_user_id`` absent means an explicit
    adjudicated no-fault finding — never an inference from the outcome.
    """

    model_config = ConfigDict(extra="forbid")

    decision: Literal["FAVOUR_WORKER", "FAVOUR_EMPLOYER", "SPLIT", "NEUTRAL"]
    split_worker_pct: int | None = Field(default=None, ge=0, le=100)
    neutral_worker_pct: int | None = Field(default=None, ge=0, le=100)
    fault_attributed_to_user_id: uuid.UUID | None = None
    frivolous: bool = False
    decision_note: str = Field(min_length=10, max_length=4000)
    evidence_assessment: str = Field(min_length=10, max_length=4000)


class AdminDecisionCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=2000)


__all__ = [
    "AdminAssign",
    "AdminDecide",
    "AdminDecisionCheck",
    "AdminMessageCreate",
    "DisputeEvidenceCreate",
    "DisputeMessageCreate",
    "DisputeRaise",
]
