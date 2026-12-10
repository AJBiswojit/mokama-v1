"""Shared fixtures and helpers for the Prompt 10 job-management tests.

Everything here uses the real PostgreSQL test database, the real ASGI app, real
access tokens and the real typed settings service. No business path is mocked.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from base64 import urlsafe_b64encode
from typing import Any

import httpx
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.db.models.identity import (
    AuthSession,
    Consent,
    EmployerProfile,
    User,
    UserRoleAssignment,
)
from app.db.models.reference import Block, District, State, Trade
from app.main import create_app
from app.modules.auth.tokens import issue_access
from app.modules.users.service import _NOTICES  # the notice versions the gate uses

NOW = dt.datetime(2026, 12, 10, 6, 0, tzinfo=dt.UTC)


def app_settings(base: Settings) -> Settings:
    """Deterministic secrets so tokens and cursors verify inside one test."""
    from app.core.security import generate_token

    return base.model_copy(
        update={
            "jwt_secrets": [generate_token()],
            "admin_jwt_secrets": [generate_token()],
            "identity_encryption_keys": [
                urlsafe_b64encode(uuid.uuid4().bytes + uuid.uuid4().bytes).decode()
            ],
        }
    )


async def reference_data(sessions: Any, *, label: str | None = None) -> dict[str, uuid.UUID]:
    """Insert one independent state/district/block/trade chain.

    Codes and slugs are unique per call so a test can build a second,
    deliberately unrelated hierarchy in the same transaction.
    """
    state, district, block, trade = (uuid.uuid4() for _ in range(4))
    tag = uuid.uuid4().hex[:8]
    label = label or "Odisha"
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(State(id=state, code=tag[:4].upper(), name_en=label))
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
    role_status: str = "active",
    status: str = "active",
    adult: str = "self_declared",
    consents: bool = True,
    complete_profile: bool = True,
    refs: dict[str, uuid.UUID],
    phone: str | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Create an employer account in an explicit state and return (id, session)."""
    user_id, session_id = uuid.uuid4(), uuid.uuid4()
    phone = phone or f"+9198{uuid.uuid4().int % 10**8:08d}"
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            User(
                id=user_id,
                phone_e164=phone,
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


async def make_worker(sessions: Any, *, now: dt.datetime, refs: dict[str, uuid.UUID]) -> uuid.UUID:
    user_id = uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            User(
                id=user_id,
                phone_e164=f"+9197{uuid.uuid4().int % 10**8:08d}",
                phone_verified_at=now,
                language="en",
                status="active",
                adult_eligibility_status="self_declared",
            )
        )
        await uow.session.flush()
        uow.session.raw.add(
            UserRoleAssignment(user_id=user_id, role="worker", role_status="active")
        )
    return user_id


async def add_auth_session(
    sessions: Any, user_id: uuid.UUID, session_id: uuid.UUID, now: dt.datetime
) -> None:
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            AuthSession(
                id=session_id,
                user_id=user_id,
                family_id=uuid.uuid4(),
                token_hash=f"hash:{session_id}",
                auth_method="otp",
                issued_at=now,
                expires_at=now + dt.timedelta(days=2),
            )
        )


def headers(
    settings: Settings, user_id: uuid.UUID, session_id: uuid.UUID, clock: Any
) -> dict[str, str]:
    token = issue_access(
        settings,
        user_id=user_id,
        session_id=session_id,
        roles=["worker", "employer"],
        now=clock.now(),
    )
    return {"Authorization": f"Bearer {token}"}


def job_body(
    refs: dict[str, uuid.UUID],
    *,
    job_type: str = "per_day",
    start_date: dt.date | str | None = None,
    end_date: dt.date | str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    # ISO strings are accepted so a parametrised case can express "yesterday"
    # without building a date object.
    start = dt.date.fromisoformat(start_date) if isinstance(start_date, str) else start_date
    start = start or dt.date(2026, 12, 20)
    if isinstance(end_date, str):
        end_date = dt.date.fromisoformat(end_date)
    body: dict[str, Any] = {
        "title": "Boundary wall repair",
        "description": "Repair the boundary wall of a small shop near the block office.",
        "trade_id": str(refs["trade"]),
        "job_type": job_type,
        "start_date": start.isoformat(),
        "end_date": (end_date or start).isoformat(),
        "start_time": "09:00:00",
        "shift_end_time": "17:00:00",
        "state_id": str(refs["state"]),
        "district_id": str(refs["district"]),
        "block_id": str(refs["block"]),
        "address_text": "Plot 14, near Balakati bus stop",
        "pincode": "752100",
    }
    if job_type == "per_day":
        body["wage_per_day_paise"] = 60000
    else:
        body["rate_per_hour_paise"] = 8000
        body["max_hours"] = "6.0"
    body.update(overrides)
    return body


def job_create_body(refs: dict[str, uuid.UUID], **overrides: Any) -> Any:
    """``job_body()`` as the validated request model, for service-level tests."""
    from app.modules.jobs.schemas import JobCreate

    return JobCreate.model_validate(job_body(refs, **overrides))


def client_for(app: Any) -> httpx.AsyncClient:
    """An ASGI client that presents its own peer address.

    ``current_user`` charges every authenticated request to the Prompt 01
    default limiter (60 per minute, keyed by client address). A suite that makes
    dozens of calls from one shared address would eventually be throttled, and a
    429 says nothing about job management. Each client therefore gets its own
    address, so the limiter stays armed and per-test isolation is real rather
    than asserted away by disabling it.
    """
    octet = uuid.uuid4().int % 65536
    address = f"10.{(octet >> 8) & 0xFF}.{octet & 0xFF}.{(octet >> 3) & 0xFF}"
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(address, 49152)),
        base_url="http://mokama.test",
    )


__all__ = [
    "NOW",
    "add_auth_session",
    "app_settings",
    "client_for",
    "create_app",
    "headers",
    "job_body",
    "make_employer",
    "make_worker",
    "reference_data",
]
