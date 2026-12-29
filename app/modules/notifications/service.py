"""Notification inbox, preferences and outbox-driven materialization service."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import Settings
from app.core.errors import Forbidden, NotFound, ValidationFailed
from app.core.pagination import SORT_CREATED_DESC, Cursor, CursorCodec, resolve_limit
from app.core.security import hmac_sha256
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.identity import PhoneChangeRequest, User
from app.db.models.trust_ops import Notification, NotificationDelivery
from app.modules.auth.recovery import recovery_old_identity
from app.modules.notifications import repository
from app.modules.notifications.catalogue import (
    ADMIN_ONLY_TYPES,
    ALL_TYPES,
    INTEGRATION_TYPES,
    PARAMETER_SCHEMAS,
    REQUIRED_TYPES,
    SUSPENDED_READABLE_TYPES,
    TemplateProcessingError,
    render_template,
)
from app.modules.notifications.channels import (
    CRITICAL_SMS_TYPES,
    EMAIL_RECEIPT_TYPES,
    MANDATORY_SECURITY_TYPES,
    SUPPORTED_CHANNELS,
    effective_channels,
)

EVENT_NOTIFICATION_TYPES: dict[str, str] = {
    "account_approved": "account_approved",
    "account_rejected": "account_rejected",
    # Prompt 18: admin suspension queues the existing account_suspended type
    # through the same durable outbox identity discipline.
    "account.suspended": "account_suspended",
    "verification-documents.decided": "verification_document_decided",
    "profile-changes.decided": "profile_change_decided",
    "recovery.review_rejected": "recovery_review_rejected",
    "recovery.old_phone_notice_requested": "recovery_old_phone_notice",
    "recovery.completed": "recovery_completed",
    "honour.score_changed": "honour_changed",
    "honour.appeal_decided": "honour_appeal_decided",
    # Prompt 10 job lifecycle. Cancellation and expiry are separate event types
    # with separate durable identities, so an automatic expiry can never be
    # delivered as an employer-initiated cancellation.
    "job.cancelled": "job_cancelled",
    "job.expired": "job_expired",
    # Prompt 11 discovery: per-recipient blast intent, individual interest
    # intent and the delayed batched summary are distinct durable occurrences
    # with distinct event identities.
    "match_blast.new_job": "match_blast_new_job",
    "interest.received": "interest_received",
    "interest.batch_summary": "interest_batch_summary",
    # Prompt 12 request lifecycle. Each is a distinct durable occurrence with its
    # own event identity, so no replay can double-deliver and no mode can borrow
    # another's wording (``booking_funded`` is never used for RECORD_ONLY).
    "request.received": "request_received",
    "request.accepted": "request_accepted",
    "request.rejected": "request_rejected",
    "request.expired": "request_expired",
    "request.withdrawn": "request_withdrawn",
    "job.reopened": "job_reopened",
    "external_payment.declared": "external_payment_update",
    "external_payment.confirmed": "external_payment_update",
    "external_payment.contested": "external_payment_update",
    "external_payment.expired": "external_payment_update",
    "payment.funding_needed": "funding_needed",
    "payment.funding_reminder": "funding_reminder",
    "payment.funding_expired": "funding_expired",
    "payment.booking_funded": "booking_funded",
    "payment.released": "payment_released",
    "payment.failed_needs_action": "payment_failed_needs_action",
    "payment.hold_expiry_warning": "hold_expiry_warning",
    "payment.refund_issued": "refund_issued",
    "payment.cancellation_compensation": "cancellation_compensation",
    # Prompt 15 daily work execution. The worker-arrival notice is an
    # employer-only in-app type; the remaining types are per-recipient
    # occurrences keyed off their own durable outbox identities.
    "work.worker_arrived": "worker_arrived",
    "work.arrival_auto_confirmed": "arrival_auto_confirmed",
    "work.arrival_confirmed_to_worker": "arrival_auto_confirmed",
    "work.finished": "work_finished_review_started",
    "work.approval_reminder": "approval_reminder",
    "work.auto_approved": "work_auto_approved",
    "work.no_show_reminder": "no_show_reminder",
    "work.no_show_declared": "no_show_declared",
    "work.no_show_decided": "no_show_declared",
    "work.wage_proposal_received": "wage_proposal_received",
    "work.wage_proposal_decided": "wage_proposal_decided",
    # Prompt 16 O5'/O8A: the canonical hourly clock-out reminder is a durable,
    # localized notification. The deprecated HOURLY_CLOCK_OUT_REMINDER alias
    # never gets an event type of its own.
    "work.clock_out_reminder": "clock_out_reminder",
    "work.early_finish_requested": "early_finish_requested",
    "work.early_finish_decided": "early_finish_decided",
    "external_payment.due": "external_payment_update",
    # Prompt 17 disputes: each occurrence is a distinct durable outbox
    # identity; admin SLA alerts travel the AuditLog alert surface, not
    # user notifications.
    "dispute.raised": "dispute_raised",
    "dispute.response_due": "dispute_response_due",
    "dispute.decided": "dispute_decided",
    "dispute.message": "dispute_message",
}
EVENT_FIELDS: dict[str, frozenset[str]] = {
    "account_approved": frozenset({"user_id", "role", "state", "language"}),
    "account_rejected": frozenset({"user_id", "role", "state", "language"}),
    "account.suspended": frozenset({"user_id"}),
    "verification-documents.decided": frozenset({"user_id", "role", "state", "language"}),
    "profile-changes.decided": frozenset({"user_id", "role", "state", "language"}),
    "recovery.review_rejected": frozenset({"request_id", "user_id", "language"}),
    "recovery.old_phone_notice_requested": frozenset({"request_id"}),
    "recovery.completed": frozenset({"request_id", "user_id", "language"}),
    "honour.score_changed": frozenset({"user_id", "role", "language"}),
    "honour.appeal_decided": frozenset({"user_id", "role", "state", "language"}),
    "job.cancelled": frozenset({"user_id", "job_id", "origin"}),
    "job.expired": frozenset({"user_id", "job_id", "origin"}),
    "match_blast.new_job": frozenset({"user_id", "job_id"}),
    "interest.received": frozenset({"user_id", "job_id"}),
    "interest.batch_summary": frozenset({"user_id", "job_id", "count"}),
    "request.received": frozenset({"user_id", "request_id", "job_id", "payment_mode", "role"}),
    "request.accepted": frozenset({"user_id", "request_id", "job_id", "payment_mode", "role"}),
    "request.rejected": frozenset({"user_id", "request_id", "job_id", "role"}),
    "request.expired": frozenset({"user_id", "request_id", "job_id", "role"}),
    "request.withdrawn": frozenset({"user_id", "request_id", "job_id", "role"}),
    "job.reopened": frozenset({"user_id", "job_id", "role"}),
    "external_payment.declared": frozenset({"user_id", "update_kind"}),
    "external_payment.confirmed": frozenset({"user_id", "update_kind"}),
    "external_payment.contested": frozenset({"user_id", "update_kind"}),
    "external_payment.expired": frozenset({"user_id", "update_kind"}),
    **{
        event: frozenset({"user_id"})
        for event in (
            "payment.funding_needed",
            "payment.funding_reminder",
            "payment.funding_expired",
            "payment.booking_funded",
            "payment.released",
            "payment.failed_needs_action",
            "payment.hold_expiry_warning",
            "payment.refund_issued",
            "payment.cancellation_compensation",
        )
    },
    # Prompt 15 events carry exactly the recipient; role is a locked
    # recipient context, not payload data. No amount, location or identity
    # detail is permitted in notification payloads.
    **{
        event: frozenset({"user_id"})
        for event in (
            "work.worker_arrived",
            "work.arrival_auto_confirmed",
            "work.arrival_confirmed_to_worker",
            "work.finished",
            "work.approval_reminder",
            "work.auto_approved",
            "work.no_show_reminder",
            "work.no_show_declared",
            "work.no_show_decided",
            "work.wage_proposal_received",
            "work.wage_proposal_decided",
            "work.clock_out_reminder",
            "dispute.raised",
            "dispute.response_due",
            "dispute.decided",
            "dispute.message",
        )
    },
    "external_payment.due": frozenset({"user_id", "update_kind"}),
}


class NotificationService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        clock: Clock,
    ) -> None:
        self.sessions = sessions
        self.settings = settings
        self.clock = clock
        self.cursor_codec = CursorCodec(
            settings.app_secret.get_secret_value(),
            ttl_seconds=settings.pagination_cursor_ttl_seconds,
        )

    async def list_for_user(
        self,
        user_id: uuid.UUID,
        *,
        cursor_token: str | None,
        requested_limit: int | None,
        restricted_session: bool = False,
    ) -> dict[str, Any]:
        limit = resolve_limit(
            requested_limit,
            default=self.settings.pagination_default_limit,
            maximum=self.settings.pagination_max_limit,
        )
        filters = {"user_id": str(user_id)}
        decoded: Cursor | None = None
        if cursor_token:
            decoded = self.cursor_codec.decode(
                cursor_token,
                sort=SORT_CREATED_DESC,
                filters=filters,
                now=self.clock.now(),
                caller=str(user_id),
            )
        async with UnitOfWork(self.sessions) as uow:
            types = await self._inbox_types(
                uow.session, user_id, restricted_session=restricted_session
            )
            rows = await repository.list_notifications(
                uow.session, user_id, cursor=decoded, limit=limit, types=types
            )
            has_more = len(rows) > limit
            items = rows[:limit]
            next_cursor = None
            if has_more and items:
                last = items[-1]
                next_cursor = self.cursor_codec.encode(
                    created_at=last.created_at,
                    row_id=last.id,
                    sort=SORT_CREATED_DESC,
                    filters=filters,
                    now=self.clock.now(),
                    caller=str(user_id),
                )
            unread = await repository.unread_count(uow.session, user_id, types=types)
            return {
                "items": [self._public_item(row) for row in items],
                "next_cursor": next_cursor,
                "has_more": has_more,
                "limit": limit,
                "unread_count": unread,
            }
        raise AssertionError("unreachable")

    async def unread_count(self, user_id: uuid.UUID, *, restricted_session: bool = False) -> int:
        async with UnitOfWork(self.sessions) as uow:
            types = await self._inbox_types(
                uow.session, user_id, restricted_session=restricted_session
            )
            return await repository.unread_count(uow.session, user_id, types=types)
        raise AssertionError("unreachable")

    async def stream_position(self, user_id: uuid.UUID) -> int:
        async with UnitOfWork(self.sessions) as uow:
            await self._authorized_account(uow.session, user_id)
            return await repository.current_stream_sequence(uow.session, user_id)
        raise AssertionError("unreachable")

    async def stream_after(
        self, user_id: uuid.UUID, sequence: int, *, limit: int = 100
    ) -> list[Notification]:
        async with UnitOfWork(self.sessions) as uow:
            await self._authorized_account(uow.session, user_id)
            return await repository.stream_after(uow.session, user_id, sequence, limit=limit)
        raise AssertionError("unreachable")

    async def mark_read(
        self,
        user_id: uuid.UUID,
        notification_id: uuid.UUID,
        *,
        restricted_session: bool = False,
    ) -> dict[str, Any]:
        async with UnitOfWork(self.sessions) as uow:
            types = await self._inbox_types(
                uow.session, user_id, restricted_session=restricted_session
            )
            row = await repository.owner_notification(uow.session, user_id, notification_id)
            if row is None or (types is not None and row.notification_type not in types):
                raise NotFound()
            if row.read_at is None:
                read_at = self.clock.now()
                await repository.mark_read(uow.session, user_id, notification_id, read_at)
                row.read_at = read_at
            return {
                "id": str(notification_id),
                "read_at": row.read_at.isoformat(),
            }
        raise AssertionError("unreachable")

    async def mark_all_read(
        self, user_id: uuid.UUID, *, restricted_session: bool = False
    ) -> dict[str, int]:
        async with UnitOfWork(self.sessions) as uow:
            types = await self._inbox_types(
                uow.session, user_id, restricted_session=restricted_session
            )
            count = await repository.mark_all_read(
                uow.session, user_id, self.clock.now(), types=types
            )
            return {"updated": count}
        raise AssertionError("unreachable")

    async def get_preferences(self, user_id: uuid.UUID) -> dict[str, Any]:
        async with UnitOfWork(self.sessions) as uow:
            await self._authorized_account(uow.session, user_id)
            rows = await repository.preferences(uow.session, user_id)
            explicit = {(row.channel, row.event_class): row.enabled for row in rows}
            return {
                "items": [
                    {
                        "channel": channel,
                        "event_class": event_class,
                        "enabled": self._effective_preference(channel, event_class, explicit),
                        "explicit": (channel, event_class) in explicit,
                    }
                    for event_class in sorted(ALL_TYPES - ADMIN_ONLY_TYPES)
                    for channel in sorted(SUPPORTED_CHANNELS)
                    if self._preference_supported(channel, event_class)
                ]
            }
        raise AssertionError("unreachable")

    async def update_preferences(
        self, user_id: uuid.UUID, changes: list[dict[str, Any]]
    ) -> dict[str, Any]:
        keys = [(item["channel"], item["event_class"]) for item in changes]
        if len(keys) != len(set(keys)):
            raise ValidationFailed(details={"reason": "duplicate_preference"})
        for item in changes:
            channel = item["channel"]
            event_class = item["event_class"]
            enabled = item["enabled"]
            if channel not in SUPPORTED_CHANNELS or event_class not in ALL_TYPES - ADMIN_ONLY_TYPES:
                raise ValidationFailed(details={"reason": "unsupported_preference"})
            if not self._preference_supported(channel, event_class):
                raise ValidationFailed(details={"reason": "unsupported_channel_category"})
            if channel == "in_app" and not enabled:
                raise ValidationFailed(details={"reason": "in_app_required"})
            if event_class in MANDATORY_SECURITY_TYPES and channel == "sms" and not enabled:
                raise ValidationFailed(details={"reason": "mandatory_security_notice"})
        async with UnitOfWork(self.sessions) as uow:
            await self._authorized_account(uow.session, user_id)
            await repository.upsert_preferences(uow.session, user_id, changes)
            rows = await repository.preferences(uow.session, user_id)
            return {
                "items": [
                    {"channel": row.channel, "event_class": row.event_class, "enabled": row.enabled}
                    for row in rows
                ]
            }
        raise AssertionError("unreachable")

    async def materialize_outbox_event(
        self,
        session: TransactionSession,
        *,
        event_key: str,
        event_type: str,
        aggregate_id: uuid.UUID,
        payload: dict[str, Any],
    ) -> tuple[uuid.UUID, uuid.UUID, int] | None:
        """Materialize one allowlisted producer event within the caller's transaction."""
        notification_type = EVENT_NOTIFICATION_TYPES.get(event_type)
        if notification_type is None:
            raise TemplateProcessingError("unsupported outbox event type")
        allowed_fields = EVENT_FIELDS[event_type]
        if set(payload) != allowed_fields:
            raise TemplateProcessingError("outbox payload does not match its event schema")
        recovery: PhoneChangeRequest | None = None
        if event_type == "recovery.old_phone_notice_requested":
            if payload.get("request_id") != str(aggregate_id):
                raise TemplateProcessingError("recovery request identity mismatch")
            request_id = aggregate_id
            recovery = await repository.recovery_request(session, request_id)
            if recovery is None:
                raise TemplateProcessingError("recovery request is missing")
            user_id = recovery.user_id
        else:
            try:
                user_id = uuid.UUID(str(payload["user_id"]))
            except (KeyError, ValueError, TypeError) as exc:
                raise TemplateProcessingError("outbox recipient is invalid") from exc
            if event_type.startswith("recovery.") and payload.get("request_id") != str(
                aggregate_id
            ):
                raise TemplateProcessingError("recovery request identity mismatch")

        user = await repository.account(session, user_id, lock=True)
        if user is None or user.deleted_at is not None or user.status == "deleted":
            raise TemplateProcessingError("notification recipient unavailable")
        role_context = payload.get("role")
        if ("role" in payload and role_context not in {"worker", "employer"}) or (
            role_context not in (None, "worker", "employer")
        ):
            raise TemplateProcessingError("notification role context is invalid")
        if "language" in payload and payload["language"] not in {"en", "hi", "or"}:
            raise TemplateProcessingError("notification event language is invalid")
        if "state" in payload and not isinstance(payload["state"], str):
            raise TemplateProcessingError("notification event state is invalid")
        if event_type.startswith("recovery."):
            recovery = await repository.recovery_request(session, aggregate_id, lock=True)
            expected_state = {
                "recovery.old_phone_notice_requested": "approved",
                "recovery.review_rejected": "rejected",
                "recovery.completed": "completed",
            }[event_type]
            if recovery is None or recovery.user_id != user.id or recovery.state != expected_state:
                raise TemplateProcessingError("recovery event prerequisites are not satisfied")
            if event_type == "recovery.old_phone_notice_requested":
                self._validate_recovery_request(user, recovery)
        dedupe_key = (
            "outbox:v1:"
            + hashlib.sha256(f"{event_key}|{user_id}|{notification_type}".encode()).hexdigest()
        )
        existing = await repository.notification_by_dedupe_key(session, dedupe_key)
        if existing is not None:
            return existing.id, existing.user_id, existing.stream_seq

        render_params = {
            key: (role_context if key == "role" else payload[key])
            for key in PARAMETER_SCHEMAS[notification_type]
            if (key == "role" and role_context is not None) or key in payload
        }
        rendered = render_template(notification_type, user.language, render_params)
        sequence = await repository.increment_stream_sequence(session, user)
        notification = Notification(
            user_id=user.id,
            notification_type=notification_type,
            title_code=rendered.title_code,
            body_code=rendered.body_code,
            params={},
            entity_type=("phone-recoveries" if event_type.startswith("recovery.") else None),
            entity_id=aggregate_id if event_type.startswith("recovery.") else None,
            dedupe_key=dedupe_key,
            language=rendered.language,
            template_version=rendered.version,
            role_context=role_context,
            rendered_title=rendered.title,
            rendered_body=rendered.body,
            stream_seq=sequence,
        )
        await repository.add_notification(session, notification)
        preference_map = await repository.preference_map(session, user.id)
        channels = effective_channels(
            notification_type,
            preference_map,
            email_verified=user.email_verified_at is not None,
        )
        for channel in channels:
            operation_key = (
                f"recovery.old_phone_notice_requested:{aggregate_id}"
                if event_type == "recovery.old_phone_notice_requested" and channel == "sms"
                else f"notification:{notification.id}:{channel}"
            )
            recipient_binding_hash = None
            if channel in {"sms", "whatsapp"} and user.phone_e164:
                recipient_binding_hash = hmac_sha256(
                    self.settings.otp_hmac_secret.get_secret_value(),
                    f"notification-recipient:{channel}:{user.phone_e164}",
                )
            elif channel == "email" and user.email:
                recipient_binding_hash = hmac_sha256(
                    self.settings.otp_hmac_secret.get_secret_value(),
                    f"notification-recipient:email:{user.email.strip().casefold()}",
                )
            if event_type == "recovery.old_phone_notice_requested" and channel == "sms":
                assert recovery is not None
                recipient_binding_hash = recovery.old_identity_hash
            delivery = NotificationDelivery(
                notification_id=notification.id,
                channel=channel,
                status="delivered" if channel == "in_app" else "queued",
                operation_key=operation_key,
                outcome="confirmed" if channel == "in_app" else None,
                delivered_at=self.clock.now() if channel == "in_app" else None,
                sent_at=self.clock.now() if channel == "in_app" else None,
                next_attempt_at=self.clock.now() if channel != "in_app" else None,
                recipient_binding_hash=recipient_binding_hash,
            )
            await repository.add_delivery(session, delivery)
        return notification.id, user.id, sequence

    def _validate_recovery_request(self, user: User, recovery: Any) -> None:
        now = self.clock.now()
        secret = self.settings.otp_hmac_secret.get_secret_value()
        if (
            recovery.user_id != user.id
            or recovery.state != "approved"
            or recovery.expires_at <= now
            or recovery.new_phone_verified_at is None
            or recovery.not_before is None
            or recovery.old_identity_hash is None
            or not recovery.reviewed_by
            or not recovery.review_evidence_ids
            or user.phone_verified_at is None
            or user.deleted_at is not None
            or user.status in {"suspended", "deleted"}
            or recovery.old_identity_hash != recovery_old_identity(secret, user)
        ):
            raise TemplateProcessingError("recovery notice prerequisites are not satisfied")

    async def _inbox_types(
        self,
        session: TransactionSession,
        user_id: uuid.UUID,
        *,
        restricted_session: bool,
    ) -> frozenset[str] | None:
        """Type filter for inbox read-back (Prompt 18 suspended projection).

        Returns ``None`` for an ordinary session of an active account (the
        full inbox). A suspended account — or any restricted session, which
        stays restricted even after restoration — sees only the positive
        ``SUSPENDED_READABLE_TYPES`` allowlist, so pagination, unread
        counts and mark-read can never disclose excluded notices. Deleted
        and rejected accounts keep the existing blanket refusal.
        """
        user = await repository.account(session, user_id)
        if user is None or user.deleted_at is not None or user.status in {"deleted", "rejected"}:
            raise Forbidden(details={"reason": "account_unavailable"})
        if restricted_session or user.status == "suspended":
            return SUSPENDED_READABLE_TYPES
        return None

    async def _authorized_account(self, session: TransactionSession, user_id: uuid.UUID) -> User:
        user = await repository.account(session, user_id)
        if user is None or user.deleted_at is not None or user.status in {"suspended", "deleted"}:
            raise Forbidden(details={"reason": "account_unavailable"})
        return user

    @staticmethod
    def _preference_supported(channel: str, event_class: str) -> bool:
        if channel == "in_app":
            return True
        if channel == "sms":
            return event_class in CRITICAL_SMS_TYPES | MANDATORY_SECURITY_TYPES
        if channel == "email":
            return event_class in EMAIL_RECEIPT_TYPES
        return channel == "whatsapp"

    @staticmethod
    def _effective_preference(
        channel: str, event_class: str, explicit: dict[tuple[str, str], bool]
    ) -> bool:
        if channel == "in_app":
            return True
        if event_class in MANDATORY_SECURITY_TYPES and channel == "sms":
            return True
        return explicit.get((channel, event_class), False)

    @staticmethod
    def _public_item(row: Notification) -> dict[str, Any]:
        # Legacy rows without a frozen snapshot get generic safe content rather
        # than exposing codes or re-rendering against a new catalogue version.
        return {
            "id": str(row.id),
            "type": row.notification_type,
            "title": row.rendered_title or "Notification",
            "body": row.rendered_body or "Open MoKama to view this update.",
            "language": row.language,
            "template_version": row.template_version,
            "role_context": row.role_context,
            "entity_type": row.entity_type,
            "entity_id": str(row.entity_id) if row.entity_id else None,
            "created_at": row.created_at.isoformat(),
            "read_at": row.read_at.isoformat() if row.read_at else None,
            "stream_seq": row.stream_seq,
        }


__all__ = [
    "EVENT_NOTIFICATION_TYPES",
    "INTEGRATION_TYPES",
    "REQUIRED_TYPES",
    "NotificationService",
]
