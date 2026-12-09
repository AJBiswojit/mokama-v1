"""Operator-only provisioning and independently verified reviewer associations."""

from __future__ import annotations

import uuid

from app.core.clock import SystemClock
from app.core.config import Settings
from app.core.errors import Conflict, NotFound
from app.core.uow import UnitOfWork
from app.db.models.identity import AdminUser
from app.modules.admin_auth import repository as repo
from app.modules.admin_auth.audit import audit
from app.modules.reference.operator import create_operator_engine, operator_sessionmaker


async def apply_operator_change(
    settings: Settings, attest: bool, email: str, name: str, digest: str, linked: uuid.UUID | None
) -> None:
    if not settings.migration_database_url:
        raise RuntimeError("Explicit operator database URL required")
    engine = create_operator_engine(settings)
    try:
        async with UnitOfWork(operator_sessionmaker(engine)) as uow:
            await repo.lock_admin_changes(uow.session)
            now = SystemClock().now()
            if attest:
                prior = await repo.by_email(uow.session, email)
                if prior is None or (row := await repo.account(uow.session, prior.id)) is None:
                    raise NotFound()
                if not row.review_identity_attested or row.linked_user_id != linked:
                    await repo.expire_approvals(uow.session, row.id)
                row.linked_user_id = linked
                row.review_identity_attested = True
                action = "admin.reviewer_identity_attested"
            else:
                existing = await repo.admins(uow.session)
                bootstrapped = await repo.operator_bootstrap_targets(uow.session)
                if (
                    len(bootstrapped) >= 2
                    or (not bootstrapped and existing)
                    or not bootstrapped.issubset(
                        row.id
                        for row in existing
                        if row.role == "super_admin" and row.status == "active"
                    )
                ):
                    raise Conflict()
                if await repo.by_email(uow.session, email):
                    raise Conflict()
                row = AdminUser(
                    id=uuid.uuid4(),
                    email=email,
                    full_name=name,
                    password_hash=digest,
                    role="super_admin",
                )
                uow.session.raw.add(row)
                action = "admin.operator_bootstrap"
            audit(
                uow.session, actor=None, action=action, entity="admin_user", target=row.id, now=now
            )
    finally:
        await engine.dispose()
