"""Shared fixtures for the Prompt 12 request/booking tests.

Everything runs on the real PostgreSQL test database with independent sessions,
the real ASGI app, real access tokens and the real typed settings service. The
helpers only build rows the production paths then read back; no repository or
service is mocked.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from typing import Any

from app.core.uow import UnitOfWork
from app.db.models.identity import (
    AuthSession,
    Consent,
    EmployerProfile,
    User,
    UserRoleAssignment,
    WorkerProfile,
    WorkerTrade,
)
from app.db.models.reference import Block, District, State, Trade
from app.modules.users.availability import AVAILABILITY_TTL_SECONDS
from app.modules.users.service import _NOTICES  # the notice versions the gate uses


async def reference_data(sessions: Any) -> dict[str, uuid.UUID]:
    """One independent state/district/block/trade chain."""
    state, district, block, trade = (uuid.uuid4() for _ in range(4))
    tag = uuid.uuid4().hex[:8]
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(State(id=state, code=tag[:4].upper(), name_en="Odisha"))
        uow.session.raw.add(Trade(id=trade, slug=f"trade-{tag}", name_en="Masonry"))
        await uow.session.flush()
        uow.session.raw.add(District(id=district, state_id=state, name_en="Khordha"))
        await uow.session.flush()
        uow.session.raw.add(Block(id=block, district_id=district, name_en="Balianta"))
    return {"state": state, "district": district, "block": block, "trade": trade}


async def make_employer(
    sessions: Any,
    *,
    now: dt.datetime,
    refs: dict[str, uuid.UUID],
    role_status: str = "active",
    status: str = "active",
    adult: str = "self_declared",
    consents: bool = True,
    complete_profile: bool = True,
) -> tuple[uuid.UUID, uuid.UUID]:
    """An employer account in an explicit state; returns ``(user_id, session_id)``."""
    user_id, session_id = uuid.uuid4(), uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            User(
                id=user_id,
                phone_e164=f"+9198{uuid.uuid4().int % 10**8:08d}",
                phone_verified_at=now,
                language="en",
                status=status,
                adult_eligibility_status=adult,
            )
        )
        await uow.session.flush()
        uow.session.raw.add(
            UserRoleAssignment(user_id=user_id, role="employer", role_status=role_status)
        )
        uow.session.raw.add(
            EmployerProfile(
                id=uuid.uuid4(),
                user_id=user_id,
                employer_type="individual" if complete_profile else None,
                display_name="Synthetic Employer" if complete_profile else None,
                state_id=refs["state"] if complete_profile else None,
                district_id=refs["district"] if complete_profile else None,
                block_id=refs["block"] if complete_profile else None,
            )
        )
        uow.session.raw.add(
            AuthSession(
                id=session_id,
                user_id=user_id,
                family_id=uuid.uuid4(),
                token_hash=f"hash:{session_id}",
                auth_method="otp",
                issued_at=now,
                expires_at=now + dt.timedelta(days=1),
            )
        )
        if consents:
            for notice in ("terms", "privacy_notice"):
                version, content = _NOTICES[notice]
                uow.session.raw.add(
                    Consent(
                        user_id=user_id,
                        role="employer",
                        consent_type=notice,
                        version=version,
                        content_sha256=hashlib.sha256(content.encode()).hexdigest(),
                        language="en",
                        granted=True,
                        granted_at=now,
                    )
                )
    return user_id, session_id


async def make_worker(
    sessions: Any,
    *,
    now: dt.datetime,
    refs: dict[str, uuid.UUID],
    role_status: str = "active",
    status: str = "active",
    adult: str = "self_declared",
    consents: bool = True,
    completeness: int = 100,
    is_available: bool = True,
    available_updated_at: dt.datetime | None = None,
    trade_id: uuid.UUID | None = None,
    add_trade: bool = True,
    session: bool = True,
    avg_response_seconds: int | None = None,
    no_responses: int = 0,
) -> tuple[uuid.UUID, uuid.UUID]:
    """A worker account in an explicit state; returns ``(user_id, session_id)``."""
    user_id, session_id = uuid.uuid4(), uuid.uuid4()
    profile_id = uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            User(
                id=user_id,
                phone_e164=f"+9197{uuid.uuid4().int % 10**8:08d}",
                phone_verified_at=now,
                language="en",
                status=status,
                adult_eligibility_status=adult,
            )
        )
        await uow.session.flush()
        uow.session.raw.add(
            UserRoleAssignment(user_id=user_id, role="worker", role_status=role_status)
        )
        uow.session.raw.add(
            WorkerProfile(
                id=profile_id,
                user_id=user_id,
                full_name="Synthetic Worker",
                experience_years=3,
                state_id=refs["state"],
                district_id=refs["district"],
                block_id=refs["block"],
                pincode="752100",
                is_available=is_available,
                available_updated_at=available_updated_at or now,
                profile_completeness=completeness,
                avg_response_seconds=avg_response_seconds,
                no_responses=no_responses,
            )
        )
        if add_trade:
            uow.session.raw.add(
                WorkerTrade(
                    worker_id=profile_id,
                    trade_id=trade_id or refs["trade"],
                    is_primary=True,
                )
            )
        if session:
            uow.session.raw.add(
                AuthSession(
                    id=session_id,
                    user_id=user_id,
                    family_id=uuid.uuid4(),
                    token_hash=f"hash:{session_id}",
                    auth_method="otp",
                    issued_at=now,
                    expires_at=now + dt.timedelta(days=1),
                )
            )
        if consents:
            for notice in ("terms", "privacy_notice"):
                version, content = _NOTICES[notice]
                uow.session.raw.add(
                    Consent(
                        user_id=user_id,
                        role="worker",
                        consent_type=notice,
                        version=version,
                        content_sha256=hashlib.sha256(content.encode()).hexdigest(),
                        language="en",
                        granted=True,
                        granted_at=now,
                    )
                )
    return user_id, session_id


def expired_availability_anchor(now: dt.datetime) -> dt.datetime:
    """An ``available_updated_at`` older than the fixed 24-hour window."""
    return now - dt.timedelta(seconds=AVAILABILITY_TTL_SECONDS + 60)


__all__ = [
    "expired_availability_anchor",
    "make_employer",
    "make_worker",
    "reference_data",
]
