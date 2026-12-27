"""Maker/checker foundation used only by typed owning operations."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import select

from app.core.errors import Conflict, Forbidden, NotFound
from app.core.idempotency import canonical_body
from app.core.security import sha256_hex
from app.core.uow import TransactionSession
from app.db.models.identity import AdminActionApproval, AdminUser
from app.modules.admin_auth import repository as accounts
from app.modules.admin_auth.permissions import require


def payload_digest(operation: str, target: uuid.UUID, payload: dict[str, object]) -> str:
    return sha256_hex(canonical_body([operation, str(target), payload]))


def propose(
    session: TransactionSession,
    *,
    operation: str,
    target_type: str,
    target: uuid.UUID,
    payload: dict[str, object],
    maker: uuid.UUID,
    reason: str,
    now: dt.datetime,
    amount_paise: int | None = None,
    related_assignment_id: uuid.UUID | None = None,
) -> AdminActionApproval:
    row = AdminActionApproval(
        id=uuid.uuid4(),
        operation_type=operation,
        target_type=target_type,
        target_id=target,
        amount_paise=amount_paise,
        related_assignment_id=related_assignment_id,
        maker_admin_id=maker,
        reason=reason,
        request_hash=payload_digest(operation, target, payload),
        approved_payload=payload,
        state="pending",
        expires_at=now + dt.timedelta(minutes=30),
    )
    session.raw.add(row)
    return row


async def bound_approval(
    session: TransactionSession,
    approval_id: uuid.UUID,
    *,
    operation: str,
    target: uuid.UUID,
    payload: dict[str, object],
    state: str,
    now: dt.datetime,
) -> AdminActionApproval:
    row = (
        await session.raw.execute(
            select(AdminActionApproval)
            .where(
                AdminActionApproval.id == approval_id,
                AdminActionApproval.operation_type == operation,
                AdminActionApproval.target_id == target,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFound()
    if (
        row.state != state
        or row.expires_at <= now
        or row.request_hash != payload_digest(operation, target, payload)
    ):
        raise Conflict()
    return row


async def current_approver(
    session: TransactionSession, actor: uuid.UUID | None, permission: str
) -> AdminUser:
    if actor is None:
        raise Forbidden()
    # Owning services hold the shared administrator-change advisory lock.
    # Do not take another account row lock after a recovery subject row lock.
    admin = await accounts.account(session, actor, lock=False)
    if admin is None or admin.status != "active" or not admin.totp_enabled:
        raise Forbidden()
    require(admin.role, permission)
    return admin


async def check(
    session: TransactionSession,
    row: AdminActionApproval,
    checker: uuid.UUID,
    permission: str,
    *,
    accept: bool,
) -> None:
    if checker == row.maker_admin_id:
        raise Forbidden()
    await current_approver(session, row.maker_admin_id, permission)
    row.checker_admin_id = checker
    row.state = "approved" if accept else "rejected"


async def consume(
    session: TransactionSession,
    row: AdminActionApproval,
    actor: uuid.UUID,
    permission: str,
    now: dt.datetime,
) -> None:
    if row.checker_admin_id is None or row.checker_admin_id == row.maker_admin_id:
        raise Forbidden()
    await current_approver(session, row.maker_admin_id, permission)
    await current_approver(session, row.checker_admin_id, permission)
    row.state = "executed"
    row.executed_by = actor
    row.executed_at = now
