"""Feature kill switches for AI. Fail closed: any doubt disables the feature.

AI is off unless ``AI_ENABLED=true``. Individual features can be switched off with
``AI_DISABLED_FEATURES``. A disabled feature always returns the standard ``AI_UNAVAILABLE``
error so that the caller presents the manual fallback.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from app.db.models.enums import AIFeature
from app.modules.ai.budget import AIUnavailableError


@dataclass(frozen=True, slots=True)
class AIGate:
    enabled: bool
    disabled: frozenset[AIFeature]

    @classmethod
    def from_settings(cls, *, ai_enabled: bool, ai_disabled_features: str) -> AIGate:
        names = [part.strip() for part in ai_disabled_features.split(",") if part.strip()]
        valid = {f.value: f for f in AIFeature}
        unknown = sorted(name for name in names if name not in valid)
        if unknown:
            raise ValueError(f"unknown AI_DISABLED_FEATURES entries: {unknown}")
        return cls(enabled=ai_enabled, disabled=frozenset(valid[name] for name in names))

    def is_open(self, feature: AIFeature) -> bool:
        return self.enabled and feature not in self.disabled

    def require(self, feature: AIFeature) -> None:
        if not self.enabled:
            raise AIUnavailableError(details={"reason": "ai_disabled"})
        if feature in self.disabled:
            raise AIUnavailableError(
                details={"reason": "feature_disabled", "feature": feature.value}
            )

    def snapshot(self) -> Mapping[str, bool]:
        return {f.value: self.is_open(f) for f in AIFeature}
