"""Guarded lost-phone finalizer. Prompt 07 supplies trusted durable notice evidence."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import AppEnv
from app.core.errors import Conflict, ServiceUnavailable
from app.core.security import constant_time_compare, hmac_sha256
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.identity import PhoneChangeRequest
from app.db.models.trust_ops import Notification, NotificationDelivery
from app.modules.admin_auth import repository as admins
from app.modules.admin_auth.audit import audit
from app.modules.admin_auth.permissions import RECOVERY
from app.modules.admin_auth.service import AdminAuth, Principal
from app.modules.admin_console import approvals, repository
from app.modules.admin_console.reviews import independent
from app.modules.auth.otp import normalize_phone
from app.modules.auth.recovery import recovery_old_identity

OPERATION = "recovery.complete"


@dataclass(frozen=True, slots=True)
class DeliveryEvidence:
    request_id: uuid.UUID
    original_identity_hash: str
    operation_key: str
    outcome: str
    occurred_at: dt.datetime


class NoticeEvidenceReader(Protocol):
    async def confirmed(
        self, session: TransactionSession, request_id: uuid.UUID
    ) -> DeliveryEvidence | None:
        """Read trusted durable records from the current database transaction, never a provider."""
        ...


class DatabaseNoticeEvidenceReader:
    """Read only receipt-confirmed old-phone delivery evidence from PostgreSQL."""

    async def confirmed(
        self, session: TransactionSession, request_id: uuid.UUID
    ) -> DeliveryEvidence | None:
        operation_key = f"recovery.old_phone_notice_requested:{request_id}"
        row = (
            await session.raw.execute(
                select(NotificationDelivery, Notification, PhoneChangeRequest)
                .join(Notification, Notification.id == NotificationDelivery.notification_id)
                .join(
                    PhoneChangeRequest,
                    PhoneChangeRequest.id == Notification.entity_id,
                )
                .where(
                    Notification.entity_type == "phone-recoveries",
                    Notification.user_id == PhoneChangeRequest.user_id,
                    Notification.notification_type == "recovery_old_phone_notice",
                    Notification.entity_id == request_id,
                    PhoneChangeRequest.id == request_id,
                    NotificationDelivery.channel == "sms",
                    NotificationDelivery.operation_key == operation_key,
                    NotificationDelivery.status == "delivered",
                    NotificationDelivery.outcome == "confirmed",
                    NotificationDelivery.provider_name.is_not(None),
                    NotificationDelivery.provider_message_id.is_not(None),
                    NotificationDelivery.delivered_at.is_not(None),
                    NotificationDelivery.recipient_binding_hash
                    == PhoneChangeRequest.old_identity_hash,
                )
                .with_for_update(of=NotificationDelivery)
            )
        ).one_or_none()
        if row is None:
            return None
        delivery, _, recovery = row
        if (
            recovery.old_identity_hash is None
            or delivery.delivered_at is None
            or delivery.provider_name is None
            or delivery.provider_message_id is None
        ):
            return None
        return DeliveryEvidence(
            request_id=request_id,
            original_identity_hash=recovery.old_identity_hash,
            operation_key=delivery.operation_key,
            outcome="delivered",
            occurred_at=delivery.delivered_at,
        )


class Recovery:
    def __init__(self, auth: AdminAuth, notices: NoticeEvidenceReader | None = None) -> None:
        self.auth = auth
        self.notices = notices or DatabaseNoticeEvidenceReader()

    async def _scope(
        self, session: TransactionSession, principal: Principal, target: uuid.UUID
    ) -> tuple[Any, Any, Any, dict[str, object]]:
        await admins.lock_admin_changes(session)
        actor, _ = await self.auth.authorize(session, principal, RECOVERY, recent=True)
        peek = await repository.review(session, "phone-recoveries", target)
        independent(actor, peek.user_id)
        user = await repository.subject(session, peek.user_id)
        row = await repository.review(session, "phone-recoveries", target, lock=True)
        now = self.auth.clock.now()
        secret = self.auth.settings.otp_hmac_secret.get_secret_value()
        if (
            row.state != "approved"
            or row.expires_at <= now
            or row.user_id != user.id
            or not row.reviewed_by
            or not row.review_evidence_ids
            or not row.new_phone_verified_at
            or not row.encrypted_target
            or not row.not_before
            or user.phone_verified_at is None
            or user.deleted_at is not None
            or user.status in {"suspended", "deleted"}
            or row.old_identity_hash != recovery_old_identity(secret, user)
        ):
            raise Conflict(details={"reason": "recovery_prerequisite_missing"})
        independent(await approvals.current_approver(session, row.reviewed_by, RECOVERY), user.id)
        return (
            actor,
            user,
            row,
            {
                "user_id": str(user.id),
                "old_identity": row.old_identity_hash,
                "target_hash": row.target_phone_hmac,
                "reviewed_by": str(row.reviewed_by),
                "evidence_ids": row.review_evidence_ids,
            },
        )

    async def authorize_mutation(
        self,
        principal: Principal,
        target: uuid.UUID,
        reason: str,
        *,
        approval_id: uuid.UUID | None = None,
        accept: bool = True,
    ) -> uuid.UUID:
        async with UnitOfWork(self.auth.sessions) as uow:
            actor, user, _, payload = await self._scope(uow.session, principal, target)
            now = self.auth.clock.now()
            if approval_id is None:
                record = approvals.propose(
                    uow.session,
                    operation=OPERATION,
                    target_type="phone-recoveries",
                    target=target,
                    payload=payload,
                    maker=actor.id,
                    reason=reason,
                    now=now,
                )
            else:
                record = await approvals.bound_approval(
                    uow.session,
                    approval_id,
                    operation=OPERATION,
                    target=target,
                    payload=payload,
                    state="pending",
                    now=now,
                )
                independent(
                    await approvals.current_approver(uow.session, record.maker_admin_id, RECOVERY),
                    user.id,
                )
                await approvals.check(uow.session, record, actor.id, RECOVERY, accept=accept)
            audit(
                uow.session,
                actor=actor.id,
                action="admin.recovery_authorization",
                entity="phone-recoveries",
                target=target,
                now=now,
                reason=reason,
                after={"approval_id": str(record.id), "state": record.state},
            )
            return record.id
        raise AssertionError("unit of work suppressed a result")

    async def finalize(
        self, principal: Principal, target: uuid.UUID, approval_id: uuid.UUID
    ) -> None:
        try:
            async with UnitOfWork(self.auth.sessions) as uow:
                actor, user, row, payload = await self._scope(uow.session, principal, target)
                now = self.auth.clock.now()
                approval = await approvals.bound_approval(
                    uow.session,
                    approval_id,
                    operation=OPERATION,
                    target=target,
                    payload=payload,
                    state="approved",
                    now=now,
                )
                if self.auth.settings.app_env is not AppEnv.TEST or self.notices is None:
                    raise ServiceUnavailable(
                        details={"reason": "trusted_recovery_delivery_unavailable"}
                    )
                delivery = await self.notices.confirmed(uow.session, target)
                if (
                    delivery is None
                    or delivery.request_id != target
                    or delivery.outcome != "delivered"
                    or delivery.original_identity_hash != row.old_identity_hash
                    or delivery.operation_key != f"recovery.old_phone_notice_requested:{target}"
                    or delivery.occurred_at > now
                    or delivery.occurred_at < row.new_phone_verified_at
                ):
                    raise Conflict(details={"reason": "confirmed_old_phone_notice_required"})
                if now < max(row.not_before, delivery.occurred_at + dt.timedelta(hours=24)):
                    raise Conflict(details={"reason": "recovery_cooldown"})
                assessed = {
                    item.id: item
                    for item in await repository.evidence_rows(uow.session, "phone-recoveries", row)
                }
                for item in row.review_evidence_ids:
                    if (evidence := assessed.get(uuid.UUID(item))) is None:
                        raise Conflict()
                    await repository.clean_file(uow.session, evidence, row, "phone-recoveries")
                phone = normalize_phone(
                    self.auth.cipher.decrypt(row.encrypted_target, f"recovery-target:{target}")
                )
                if not constant_time_compare(
                    row.target_phone_hmac,
                    hmac_sha256(self.auth.settings.otp_hmac_secret.get_secret_value(), phone),
                ):
                    raise Conflict()
                if phone == user.phone_e164 or await repository.phone_taken(
                    uow.session, phone, user.id
                ):
                    raise Conflict(details={"reason": "phone_unavailable"})
                for member in (approval.maker_admin_id, approval.checker_admin_id):
                    independent(
                        await approvals.current_approver(uow.session, member, RECOVERY), user.id
                    )
                await approvals.consume(uow.session, approval, actor.id, RECOVERY, now)
                user.phone_e164, user.phone_verified_at = phone, now
                user.pin_hash, user.pin_locked_until, user.pin_failed_count = None, None, 0
                user.pin_recovery_required = True
                row.state, row.completed_at = "completed", now
                await repository.revoke_user_sessions(uow.session, user.id, now)
                repository.outbox(
                    uow.session,
                    event="recovery.completed",
                    target=target,
                    kind="phone-recoveries",
                    payload={
                        "request_id": str(target),
                        "user_id": str(user.id),
                        "language": user.language,
                    },
                    now=now,
                )
                audit(
                    uow.session,
                    actor=actor.id,
                    action="admin.recovery_complete",
                    entity="phone-recoveries",
                    target=target,
                    now=now,
                    reason=approval.reason,
                    before={"state": "approved"},
                    after={"state": "completed", "approval_id": str(approval_id)},
                )
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23505":
                raise Conflict(details={"reason": "phone_unavailable"}) from exc
            raise
