"""Locked, owner-scoped access to existing Prompt 04 profile and review rows."""

from __future__ import annotations

import uuid
from typing import Any, cast

from sqlalchemy import select

from app.core.errors import Forbidden, NotFound
from app.db.models.identity import (
    EmployerProfile,
    User,
    UserRoleAssignment,
    WorkerProfile,
)


async def account(session: Any, user_id: uuid.UUID, *, lock: bool = False) -> User:
    stmt = select(User).where(User.id == user_id)
    row = (await session.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
    if row is None or row.deleted_at is not None or row.status in {"deleted", "suspended"}:
        raise Forbidden(details={"reason": "account_unavailable"})
    return cast(User, row)


async def role(
    session: Any, user_id: uuid.UUID, kind: str, *, lock: bool = False
) -> UserRoleAssignment:
    stmt = select(UserRoleAssignment).where(
        UserRoleAssignment.user_id == user_id, UserRoleAssignment.role == kind
    )
    row = (await session.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
    if row is None:
        raise Forbidden(details={"reason": "role_required"})
    return cast(UserRoleAssignment, row)


async def profile(
    session: Any, user_id: uuid.UUID, kind: str, *, lock: bool = False
) -> WorkerProfile | EmployerProfile:
    model = WorkerProfile if kind == "worker" else EmployerProfile
    stmt = select(model).where(model.user_id == user_id, model.deleted_at.is_(None))
    row = (await session.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
    if row is None:
        raise NotFound()
    return cast(WorkerProfile | EmployerProfile, row)
