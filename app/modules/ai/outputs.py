"""Strict typed model outputs. No repair-by-guessing: invalid output is rejected."""

from __future__ import annotations

import enum
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.errors import ValidationFailed


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class RiskFlagType(enum.StrEnum):
    POSSIBLE_DUPLICATE = "possible_duplicate"
    INCONSISTENT_DETAILS = "inconsistent_details"
    NEEDS_REVIEW = "needs_review"


class AIRiskFlag(StrictModel):
    """A human-review suggestion. It carries no action and cannot change state."""

    flag: RiskFlagType
    reason_code: str = Field(min_length=1, max_length=64, pattern=r"^[a-z_]+$")
    review_only: Literal[True] = True


_M = TypeVar("_M", bound=StrictModel)


def parse_strict(model: type[_M], raw_json: str) -> _M:
    """Parse model output strictly. Any deviation fails with a validation error."""
    try:
        return model.model_validate_json(raw_json, strict=True)
    except ValidationError as exc:
        raise ValidationFailed(
            details={"errors": [{"field": "model_output", "reason": "invalid_structure"}]}
        ) from exc
