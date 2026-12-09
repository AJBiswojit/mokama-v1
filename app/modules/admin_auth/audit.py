"""Allowlisted append-only audit records, written in the caller's transaction."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from app.core.request_context import current_request_id
from app.core.uow import TransactionSession
from app.db.models.trust_ops import AuditLog


def audit(
    session: TransactionSession,
    *,
    actor: uuid.UUID | None,
    action: str,
    entity: str,
    target: uuid.UUID,
    now: dt.datetime,
    reason: str | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    session.raw.add(
        AuditLog(
            actor_type="admin" if actor else "system",
            actor_id=actor,
            action=action,
            entity_type=entity,
            entity_id=target,
            created_at=now,
            request_id=current_request_id(),
            reason=reason,
            before=before,
            after=after,
        )
    )
