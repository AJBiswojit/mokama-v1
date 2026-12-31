"""Test helper: grant AI consent through the production service, never a raw insert.

Consent for AI is affirmative and purpose-specific. Tests that exercise the AI path first create a
real account, then grant the purpose through ``app.modules.ai.consent.grant``, so the fixture cannot
drift from the behaviour under test.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from app.core.clock import FrozenClock
from app.modules.ai import consent


async def grant_ai(
    sessions: Any,
    *,
    account: uuid.UUID,
    purpose: str = consent.PURPOSE_AI_PROCESSING,
    now: dt.datetime,
) -> dict[str, Any]:
    """Grant ``purpose`` for ``account`` via the real grant path. Production-mode off (test env)."""
    version, _digest = consent.AI_NOTICES[purpose]
    return await consent.grant(
        sessions,
        FrozenClock(now),
        production=False,
        account=account,
        purpose=purpose,
        version=version,
        ip_hash="0" * 64,
        agent="synthetic-test-agent",
    )
