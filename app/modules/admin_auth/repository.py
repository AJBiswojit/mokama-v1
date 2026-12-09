"""Transaction-bound administrator and session queries."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import select, text, update

from app.core.uow import TransactionSession
from app.db.models.identity import AdminSession, AdminUser
from app.db.models.trust_ops import AuditLog


async def account(
    session: TransactionSession, admin_id: uuid.UUID, *, lock: bool = True
) -> AdminUser | None:
    statement = select(AdminUser).where(AdminUser.id == admin_id)
    if lock:
        statement = statement.with_for_update()
    return (await session.raw.execute(statement)).scalar_one_or_none()


async def by_email(session: TransactionSession, email: str) -> AdminUser | None:
    return (
        await session.raw.execute(select(AdminUser).where(AdminUser.email == email))
    ).scalar_one_or_none()


async def session_by_id(session: TransactionSession, sid: uuid.UUID) -> AdminSession | None:
    return (
        await session.raw.execute(
            select(AdminSession).where(AdminSession.id == sid).with_for_update()
        )
    ).scalar_one_or_none()


async def session_by_hash(session: TransactionSession, digest: str) -> AdminSession | None:
    return (
        await session.raw.execute(select(AdminSession).where(AdminSession.token_hash == digest))
    ).scalar_one_or_none()


async def live_sessions(
    session: TransactionSession, admin_id: uuid.UUID, now: dt.datetime, idle: dt.timedelta
) -> list[AdminSession]:
    return list(
        (
            await session.raw.execute(
                select(AdminSession)
                .where(
                    AdminSession.admin_id == admin_id,
                    AdminSession.revoked_at.is_(None),
                    AdminSession.rotated_at.is_(None),
                    AdminSession.expires_at > now,
                    AdminSession.last_activity_at > now - idle,
                )
                .order_by(AdminSession.issued_at.desc())
                .limit(100)
            )
        ).scalars()
    )


async def revoke(
    session: TransactionSession,
    admin_id: uuid.UUID,
    now: dt.datetime,
    reason: str,
    family: uuid.UUID | None = None,
) -> None:
    stmt = update(AdminSession).where(
        AdminSession.admin_id == admin_id, AdminSession.revoked_at.is_(None)
    )
    if family is not None:
        stmt = stmt.where(AdminSession.family_id == family)
    await session.raw.execute(stmt.values(revoked_at=now, revoke_reason=reason))


async def lock_admin_changes(session: TransactionSession) -> None:
    await session.raw.execute(text("SELECT pg_advisory_xact_lock(7406001)"))


async def admins(session: TransactionSession) -> list[AdminUser]:
    return list((await session.raw.execute(select(AdminUser).order_by(AdminUser.id))).scalars())


async def provision(
    session: TransactionSession,
    *,
    email: str,
    name: str,
    role: str,
    password_hash: str,
    bootstrap_hash: str,
    expires: dt.datetime,
) -> AdminUser:
    from sqlalchemy import insert

    statement = (
        insert(AdminUser)
        .values(
            id=uuid.uuid4(),
            email=email,
            full_name=name,
            role=role,
            password_hash=password_hash,
            bootstrap_hash=bootstrap_hash,
            bootstrap_expires_at=expires,
        )
        .returning(AdminUser)
    )
    return (await session.raw.execute(statement)).scalar_one()


async def expire_approvals(session: TransactionSession, actor: uuid.UUID) -> None:
    from sqlalchemy import or_

    from app.db.models.identity import AdminActionApproval

    await session.raw.execute(
        update(AdminActionApproval)
        .where(
            AdminActionApproval.state.in_(("pending", "approved")),
            or_(
                AdminActionApproval.maker_admin_id == actor,
                AdminActionApproval.checker_admin_id == actor,
            ),
        )
        .values(state="expired")
    )


async def operator_bootstrap_targets(session: TransactionSession) -> set[uuid.UUID]:
    rows = await session.raw.scalars(
        select(AuditLog.entity_id).where(
            AuditLog.action == "admin.operator_bootstrap",
            AuditLog.entity_type == "admin_user",
        )
    )
    return set(rows)
