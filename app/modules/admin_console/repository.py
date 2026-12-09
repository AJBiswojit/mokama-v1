"""Review queries, association checks and atomic writes for Prompt 06."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import Select, exists, func, select, tuple_, update

from app.core.errors import NotFound
from app.core.pagination import Cursor
from app.core.uow import TransactionSession
from app.db.models.identity import (
    ApprovalRequest,
    AuthSession,
    File,
    PhoneChangeRequest,
    ProfileChangeRequest,
    RecoveryEvidence,
    User,
    VerificationDocument,
)
from app.db.models.trust_ops import OutboxEvent, RiskFlag

QUEUES = {
    "approvals": ApprovalRequest,
    "verification-documents": VerificationDocument,
    "profile-change-requests": ProfileChangeRequest,
    "phone-recoveries": PhoneChangeRequest,
}
PENDING = {
    "approvals": "submitted",
    "verification-documents": "pending",
    "profile-change-requests": "submitted",
    "phone-recoveries": "under_review",
}
PURPOSES = {
    "labour_card": "labour_card",
    "e_shram": "id_document",
    "gst": "gst_doc",
    "other_id": "id_document",
}


def state_of(row: Any) -> str:
    return str(row.status if isinstance(row, VerificationDocument) else row.state)


def overdue_approvals(now: dt.datetime) -> Select[tuple[ApprovalRequest]]:
    """Reusable SLA query; a due timestamp equal to now is already overdue."""
    return (
        select(ApprovalRequest)
        .where(ApprovalRequest.state == "submitted", ApprovalRequest.due_at <= now)
        .order_by(ApprovalRequest.due_at, ApprovalRequest.id)
    )


async def review(
    session: TransactionSession, kind: str, target: uuid.UUID, *, lock: bool = False
) -> Any:
    model: Any = QUEUES[kind]
    stmt = select(model).where(model.id == target)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = (await session.raw.execute(stmt)).scalar_one_or_none()
    if row is None or (kind == "phone-recoveries" and row.recovery_path != "lost_phone"):
        raise NotFound()
    return row


async def queue(
    session: TransactionSession,
    kind: str,
    *,
    limit: int,
    cursor: Cursor | None,
    exclude: uuid.UUID | None,
    role: str | None,
    older_than: dt.datetime | None,
    flagged: bool | None,
) -> list[Any]:
    model: Any = QUEUES[kind]
    state = model.status if kind == "verification-documents" else model.state
    stmt = select(model).where(state == PENDING[kind])
    if kind == "phone-recoveries":
        stmt = stmt.where(model.recovery_path == "lost_phone")
    elif role is not None:
        stmt = stmt.where(model.role == role)
    if older_than:
        submitted = (
            func.coalesce(model.submitted_at, model.created_at)
            if hasattr(model, "submitted_at")
            else model.created_at
        )
        stmt = stmt.where(submitted <= older_than)
    if flagged is not None:
        flag = exists(
            select(RiskFlag.id).where(RiskFlag.user_id == model.user_id, RiskFlag.status == "open")
        )
        stmt = stmt.where(flag if flagged else ~flag)
    if exclude:
        stmt = stmt.where(model.user_id != exclude)
    if cursor:
        stmt = stmt.where(tuple_(model.created_at, model.id) < (cursor.created_at, cursor.row_id))
    return list(
        (
            await session.raw.execute(
                stmt.order_by(model.created_at.desc(), model.id.desc()).limit(limit)
            )
        ).scalars()
    )


async def subject(session: TransactionSession, actor: uuid.UUID) -> User:
    row = (
        await session.raw.execute(select(User).where(User.id == actor).with_for_update())
    ).scalar_one_or_none()
    if row is None:
        raise NotFound()
    return row


async def evidence_rows(session: TransactionSession, kind: str, row: Any) -> list[Any]:
    if kind == "verification-documents":
        return [row]
    stmt: Any
    if kind == "phone-recoveries":
        stmt = select(RecoveryEvidence).where(
            RecoveryEvidence.request_id == row.id, RecoveryEvidence.user_id == row.user_id
        )
    else:
        stmt = select(VerificationDocument).where(
            VerificationDocument.user_id == row.user_id, VerificationDocument.role == row.role
        )
        if kind == "profile-change-requests" or row.document_refs is not None:
            ids = [uuid.UUID(item) for item in row.document_refs or []]
            stmt = stmt.where(VerificationDocument.id.in_(ids))
    return list((await session.raw.execute(stmt.limit(101))).scalars())


async def clean_file(session: TransactionSession, evidence: Any, row: Any, kind: str) -> File:
    expected = PURPOSES.get(evidence.doc_type)
    if expected is None or getattr(evidence, "status", None) == "rejected":
        raise NotFound()
    if kind == "phone-recoveries":
        expected = "recovery_evidence"
    stmt = select(File).where(
        File.id == evidence.file_id,
        File.owner_user_id == row.user_id,
        File.purpose == expected,
        File.is_private.is_(True),
        File.scanned_status == "clean",
        File.deleted_at.is_(None),
        File.scan_sha256 == File.sha256,
        File.scan_completed_at.is_not(None),
        File.scan_engine.is_not(None),
        File.sanitized_storage_key == File.storage_key,
    )
    if kind == "phone-recoveries":
        stmt = stmt.where(File.recovery_request_id == row.id)
    file = (await session.raw.execute(stmt.with_for_update())).scalar_one_or_none()
    if file is None:
        raise NotFound()
    return file


async def flagged(session: TransactionSession, user_id: uuid.UUID) -> bool:
    return bool(
        await session.raw.scalar(
            select(exists().where(RiskFlag.user_id == user_id, RiskFlag.status == "open"))
        )
    )


async def revoke_user_sessions(
    session: TransactionSession, user_id: uuid.UUID, now: dt.datetime
) -> None:
    await session.raw.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now, revoke_reason="lost_phone_recovered")
    )


async def phone_taken(session: TransactionSession, phone: str, user_id: uuid.UUID) -> bool:
    return bool(
        await session.raw.scalar(
            select(exists().where(User.phone_e164 == phone, User.id != user_id))
        )
    )


def outbox(
    session: TransactionSession,
    *,
    event: str,
    target: uuid.UUID,
    kind: str,
    payload: dict[str, Any],
    now: dt.datetime,
) -> None:
    session.raw.add(
        OutboxEvent(
            event_key=f"{event}:{target}",
            event_type=event,
            aggregate_type=kind,
            aggregate_id=target,
            payload=payload,
            next_attempt_at=now,
        )
    )
