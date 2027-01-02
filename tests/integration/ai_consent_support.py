"""Test helper: grant AI consent through the production service, never a raw insert.

Consent for AI is affirmative and purpose-specific. Tests that exercise the AI path first create a
real account, then grant the purpose through ``app.modules.ai.consent.grant``, so the fixture cannot
drift from the behaviour under test.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.redis import create_redis
from app.core.uow import UnitOfWork
from app.modules.ai import consent
from sqlalchemy import select


async def grant_ai(
    sessions: Any,
    *,
    account: uuid.UUID,
    purpose: str = consent.PURPOSE_AI_PROCESSING,
    now: dt.datetime,
) -> dict[str, Any]:
    """Grant ``purpose`` for ``account`` via the real grant path. Production-mode off (test env)."""
    notice = consent.notice_for(purpose, "en", production=False)
    assert notice is not None
    return await consent.grant(
        sessions,
        FrozenClock(now),
        production=False,
        account=account,
        purpose=purpose,
        language="en",
        version=notice.version,
        ip_hash="0" * 64,
        agent="synthetic-test-agent",
    )


@pytest.fixture
async def quota_redis(test_settings: Settings) -> AsyncIterator[Any]:
    """A real shared Redis client for quota tests.

    Keys are per random account, so tests never collide.
    """
    client = create_redis(test_settings)
    try:
        yield client
    finally:
        await client.aclose()


async def seed_wage_ceiling(sessionmaker: Any) -> None:
    """Operator wage-sanity ceiling at its registry default, if no row exists yet.

    The job-parse path reads this gating setting before any spend. Without a row it fails closed,
    which the tests cover separately.
    """
    from app.db.models.reference import Setting
    from app.modules.reference.settings_registry import BY_KEY

    key = "WAGE_SANITY_MAX_PAISE_PER_DAY"
    async with UnitOfWork(sessionmaker) as uow:
        present = (await uow.session.execute(select(Setting.id).where(Setting.key == key))).first()
        if present is None:
            uow.session.raw.add(Setting(key=key, value=BY_KEY[key].default))
