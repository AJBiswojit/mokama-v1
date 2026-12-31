"""Pre-submission admission for any expenditure-bearing provider call.

Order, all checked before a provider request is built:

1. Kill switches (``AI_ENABLED`` and per-feature). Refusal is ``AI_UNAVAILABLE``.
2. Price admissibility at the injected clock. Expired, missing or unverified prices fail closed.
   Expiry is exclusive: the price is inadmissible at its ``expires_at`` instant.

The circuit breaker (``app.modules.ai.circuit``) and the monetary and individual quotas are checked
by their own owners. Nothing here reads the real wall clock.
"""

from __future__ import annotations

import datetime as dt

from app.db.models.enums import AIFeature
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.gate import AIGate
from app.modules.ai.pricing import PriceUnavailableError, PriceVersion, require_admissible


def assert_expenditure_allowed(
    gate: AIGate,
    feature: AIFeature,
    price: PriceVersion,
    *,
    now: dt.datetime,
) -> PriceVersion:
    """Return the admissible price or raise ``AIUnavailableError``. Never submits anything."""
    gate.require(feature)
    try:
        return require_admissible(price, now)
    except PriceUnavailableError as exc:
        raise AIUnavailableError(details={"reason": "price_unavailable"}) from exc


__all__ = ["assert_expenditure_allowed"]
