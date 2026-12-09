"""Leased notification delivery worker with conservative ambiguous-outcome handling."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time as local_time
from typing import Any
from zoneinfo import ZoneInfo

import redis.asyncio as redis_asyncio
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import AppEnv, Settings
from app.core.logging import get_logger
from app.core.security import hmac_sha256
from app.core.uow import UnitOfWork, assert_no_active_transaction
from app.db.models.identity import PhoneChangeRequest, User
from app.db.models.trust_ops import Notification, NotificationDelivery
from app.modules.auth.recovery import recovery_old_identity
from app.modules.notifications import repository
from app.modules.notifications.channels import (
    CRITICAL_SMS_TYPES,
    MANDATORY_SECURITY_TYPES,
    effective_channels,
)
from app.modules.notifications.providers.base import (
    DeliveryAdapter,
    ProviderFailureError,
    VerifiedReceipt,
)
from app.modules.notifications.quota import NotificationQuota, QuotaConfigurationError
from app.modules.reference.settings_service import SettingsConfigurationError

logger = get_logger(__name__)
_SAFE_PROVIDER_CODE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")
_SAFE_PROVIDER_MESSAGE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")


@dataclass(frozen=True, slots=True)
class DeliveryClaim:
    delivery_id: uuid.UUID
    token: uuid.UUID
    fence: int


@dataclass(frozen=True, slots=True)
class DeliveryContext:
    delivery: NotificationDelivery
    notification: Notification
    user: User
    recipient: str
    recipient_binding_hash: str | None


class DeliveryWorker:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        clock: Clock,
        redis: redis_asyncio.Redis,
        settings_service: Any,
        adapters: Mapping[str, DeliveryAdapter] | None = None,
    ) -> None:
        self.sessions = sessions
        self.settings = settings
        self.clock = clock
        self.redis = redis
        self.settings_service = settings_service
        self.adapters = dict(adapters or {})
        self.quota = NotificationQuota(redis, settings_service)

    async def run_once(self, *, batch_size: int = 50) -> dict[str, int]:
        claims = await self._claim(batch_size)
        submitted = 0
        deferred = 0
        blocked = 0
        for claim in claims:
            outcome = await self._process(claim)
            if outcome == "submitted":
                submitted += 1
            elif outcome == "deferred":
                deferred += 1
            elif outcome == "blocked":
                blocked += 1
        return {
            "claimed": len(claims),
            "submitted": submitted,
            "deferred": deferred,
            "blocked": blocked,
        }

    async def _claim(self, limit: int) -> list[DeliveryClaim]:
        now = self.clock.now()
        claimed: list[DeliveryClaim] = []
        async with UnitOfWork(self.sessions) as uow:
            expired = await repository.expired_delivery_claims(uow.session, now=now, limit=limit)
            for delivery in expired:
                delivery.status = "failed"
                delivery.outcome = "uncertain"
                delivery.last_error = "submission_outcome_unknown_after_lease_expiry"
                delivery.lease_token = None
                delivery.lease_expires_at = None
            rows = await repository.deliveries_for_claim(
                uow.session,
                now=now,
                max_attempts=self.settings.notification_delivery_max_attempts,
                limit=limit,
            )
            for delivery in rows:
                token = uuid.uuid4()
                delivery.lease_token = token
                delivery.fencing_token += 1
                delivery.lease_expires_at = now + dt.timedelta(
                    seconds=self.settings.notification_claim_lease_seconds
                )
                claimed.append(DeliveryClaim(delivery.id, token, delivery.fencing_token))
        return claimed

    async def _process(self, claim: DeliveryClaim) -> str:
        context = await self._context(claim)
        if context is None:
            return "blocked"
        delivery = context.delivery
        channel = delivery.channel
        if channel == "sms" and context.notification.notification_type not in (
            CRITICAL_SMS_TYPES | MANDATORY_SECURITY_TYPES
        ):
            try:
                quiet_delay = await self._quiet_hours_delay()
            except SettingsConfigurationError:
                await self._finish_without_submit(claim, "blocked", "quiet_hours_unconfigured")
                return "blocked"
            if quiet_delay is not None:
                await self._defer(claim, quiet_delay, "noncritical_sms_quiet_hours")
                return "deferred"
        adapter = self.adapters.get(channel)
        if adapter is None or (self.settings.app_env is AppEnv.PROD and adapter.test_only):
            await self._finish_without_submit(claim, "blocked", "provider_unconfigured")
            return "blocked"
        if not _SAFE_PROVIDER_CODE.fullmatch(adapter.provider_name):
            await self._finish_without_submit(claim, "blocked", "provider_identity_invalid")
            return "blocked"
        if (
            not isinstance(context.notification.rendered_body, str)
            or not context.notification.rendered_body
        ):
            await self._finish_without_submit(claim, "blocked", "rendered_content_missing")
            return "blocked"
        if adapter.timeout_seconds <= 0:
            await self._finish_without_submit(claim, "blocked", "provider_timeout_not_configured")
            return "blocked"

        try:
            assert_no_active_transaction("notification provider cost estimation")
            estimated_cost = await adapter.estimate_cost_paise(
                channel=channel, body=context.notification.rendered_body
            )
            quota = await self.quota.reserve(
                user_id=str(context.user.id),
                channel=channel,
                estimated_cost_paise=estimated_cost,
            )
        except QuotaConfigurationError:
            await self._finish_without_submit(claim, "blocked", "channel_quota_unconfigured")
            return "blocked"
        except SettingsConfigurationError:
            await self._finish_without_submit(claim, "blocked", "channel_quota_unconfigured")
            return "blocked"
        except Exception as exc:
            logger.warning(
                "notification_quota_unavailable",
                delivery_id=str(delivery.id),
                error_type=type(exc).__name__,
            )
            await self._defer(
                claim, self.settings.notification_retry_initial_seconds, "quota_unavailable"
            )
            return "deferred"
        if not quota.allowed:
            await self._defer(claim, quota.retry_after_seconds, "daily_channel_limit")
            return "deferred"

        reserved = await self._reserve_submission(claim, adapter)
        if not reserved:
            return "blocked"
        try:
            assert_no_active_transaction("notification provider submission")
            result = await asyncio.wait_for(
                adapter.submit(
                    channel=channel,
                    recipient=context.recipient,
                    title=context.notification.rendered_title or "MoKama",
                    body=context.notification.rendered_body,
                    operation_key=delivery.operation_key,
                ),
                timeout=adapter.timeout_seconds,
            )
        except TimeoutError:
            await self._persist_result(claim, outcome="uncertain", error="provider_timeout")
            return "blocked"
        except ProviderFailureError as exc:
            if exc.uncertain:
                await self._persist_result(
                    claim, outcome="uncertain", error=self._safe_code(exc.code)
                )
                return "blocked"
            if exc.retryable:
                delay = self._retry_delay(delivery.operation_key, delivery.attempts + 1)
                await self._persist_retry(claim, delay, self._safe_code(exc.code))
                return "deferred"
            await self._persist_result(
                claim, outcome="definitive_failure", error=self._safe_code(exc.code)
            )
            return "blocked"
        except Exception as exc:
            await self._persist_result(
                claim,
                outcome="uncertain",
                error=f"provider_exception:{type(exc).__name__}",
            )
            return "blocked"

        if result.provider_name != adapter.provider_name:
            await self._persist_result(
                claim, outcome="uncertain", error="provider_identity_mismatch"
            )
            return "blocked"
        if result.provider_message_id is not None and not _SAFE_PROVIDER_MESSAGE_ID.fullmatch(
            result.provider_message_id
        ):
            await self._persist_result(
                claim, outcome="uncertain", error="provider_message_id_invalid"
            )
            return "blocked"
        if result.uncertain:
            await self._persist_result(
                claim,
                outcome="uncertain",
                error=self._safe_code(result.error_code or "provider_outcome_uncertain"),
                provider_name=result.provider_name,
                provider_message_id=result.provider_message_id,
            )
            return "blocked"
        if result.accepted:
            if not result.provider_message_id:
                await self._persist_result(
                    claim, outcome="uncertain", error="provider_message_id_missing"
                )
                return "blocked"
            await self._persist_accepted(
                claim,
                provider_name=result.provider_name,
                provider_message_id=result.provider_message_id,
            )
            return "submitted"
        if result.retryable:
            retry_after = result.retry_after_seconds or 0
            if retry_after < 0 or retry_after > self.settings.notification_retry_max_seconds:
                await self._persist_result(
                    claim,
                    outcome="definitive_failure",
                    error="provider_retry_after_outside_policy",
                    provider_name=result.provider_name,
                    provider_message_id=result.provider_message_id,
                )
                return "blocked"
            delay = max(
                self._retry_delay(delivery.operation_key, delivery.attempts + 1),
                retry_after,
            )
            await self._persist_retry(
                claim, delay, self._safe_code(result.error_code or "provider_retryable")
            )
            return "deferred"
        await self._persist_result(
            claim,
            outcome="definitive_failure",
            error=self._safe_code(result.error_code or "provider_rejected"),
            provider_name=result.provider_name,
            provider_message_id=result.provider_message_id,
        )
        return "blocked"

    async def _context(self, claim: DeliveryClaim) -> DeliveryContext | None:
        now = self.clock.now()
        async with UnitOfWork(self.sessions) as uow:
            delivery = await repository.get_owned_delivery(
                uow.session, claim.delivery_id, claim.token, claim.fence, now=now
            )
            joined = await repository.delivery_context(uow.session, claim.delivery_id, lock=True)
            if delivery is None or joined is None:
                return None
            delivery, notification, user = joined
            if (
                delivery.lease_token != claim.token
                or delivery.fencing_token != claim.fence
                or user.deleted_at is not None
                or user.status == "deleted"
            ):
                return None
            current_preferences = await repository.preference_map(uow.session, user.id)
            channels = effective_channels(
                notification.notification_type,
                current_preferences,
                email_verified=user.email_verified_at is not None,
            )
            if delivery.channel not in channels:
                await self._block_in_session(delivery, "preference_disabled_before_submission")
                return None
            recipient: str | None = None
            binding_hash: str | None = None
            if delivery.channel in {"sms", "whatsapp"}:
                if user.phone_verified_at is None:
                    await self._block_in_session(delivery, "verified_phone_required")
                    return None
                recipient = user.phone_e164
                expected_binding = hmac_sha256(
                    self.settings.otp_hmac_secret.get_secret_value(),
                    f"notification-recipient:{delivery.channel}:{recipient}",
                )
                if (
                    delivery.recipient_binding_hash != expected_binding
                    and notification.notification_type != "recovery_old_phone_notice"
                ):
                    await self._block_in_session(delivery, "recipient_identity_changed")
                    return None
            elif delivery.channel == "email":
                if user.email_verified_at is None or not user.email:
                    await self._block_in_session(delivery, "verified_email_required")
                    return None
                recipient = user.email
                expected_binding = hmac_sha256(
                    self.settings.otp_hmac_secret.get_secret_value(),
                    f"notification-recipient:email:{recipient.strip().casefold()}",
                )
                if delivery.recipient_binding_hash != expected_binding:
                    await self._block_in_session(delivery, "recipient_identity_changed")
                    return None
            else:
                await self._block_in_session(delivery, "unsupported_delivery_channel")
                return None

            if notification.notification_type == "recovery_old_phone_notice":
                recovery = (
                    await repository.recovery_request(
                        uow.session, notification.entity_id, lock=True
                    )
                    if notification.entity_id
                    else None
                )
                if recovery is None or not self._recovery_valid(user, recovery):
                    await self._block_in_session(delivery, "recovery_recipient_binding_invalid")
                    return None
                binding_hash = recovery.old_identity_hash
                if (
                    delivery.operation_key != f"recovery.old_phone_notice_requested:{recovery.id}"
                    or delivery.channel != "sms"
                    or delivery.recipient_binding_hash != binding_hash
                ):
                    await self._block_in_session(delivery, "recovery_operation_binding_invalid")
                    return None
            return DeliveryContext(delivery, notification, user, recipient, binding_hash)
        raise AssertionError("unreachable")

    @staticmethod
    async def _block_in_session(delivery: NotificationDelivery, error: str) -> None:
        delivery.status = "failed"
        delivery.outcome = "blocked"
        delivery.last_error = error
        delivery.lease_token = None
        delivery.lease_expires_at = None
        delivery.next_attempt_at = None

    def _recovery_valid(self, user: User, recovery: PhoneChangeRequest) -> bool:
        now = self.clock.now()
        return bool(
            recovery.user_id == user.id
            and recovery.state == "approved"
            and recovery.expires_at > now
            and recovery.new_phone_verified_at is not None
            and recovery.not_before is not None
            and recovery.old_identity_hash
            and recovery.reviewed_by
            and recovery.review_evidence_ids
            and user.phone_verified_at is not None
            and user.deleted_at is None
            and user.status not in {"suspended", "deleted"}
            and recovery.old_identity_hash
            == recovery_old_identity(self.settings.otp_hmac_secret.get_secret_value(), user)
        )

    async def _reserve_submission(self, claim: DeliveryClaim, adapter: DeliveryAdapter) -> bool:
        now = self.clock.now()
        async with UnitOfWork(self.sessions) as uow:
            delivery = await repository.get_owned_delivery(
                uow.session, claim.delivery_id, claim.token, claim.fence, now=now
            )
            if delivery is None:
                return False
            delivery.attempts += 1
            delivery.last_attempt_at = now
            # A crash from this commit onward is conservatively ambiguous. The
            # operation key is durable before any provider request can start.
            delivery.outcome = "uncertain"
            delivery.provider_name = adapter.provider_name
            timeout_lease = adapter.timeout_seconds + 30
            duration = max(self.settings.notification_claim_lease_seconds, timeout_lease)
            delivery.lease_expires_at = now + dt.timedelta(seconds=duration)
            return True
        raise AssertionError("unreachable")

    async def _finish_without_submit(self, claim: DeliveryClaim, outcome: str, error: str) -> None:
        async with UnitOfWork(self.sessions) as uow:
            delivery = await repository.get_owned_delivery(
                uow.session,
                claim.delivery_id,
                claim.token,
                claim.fence,
                now=self.clock.now(),
            )
            if delivery is None:
                return
            delivery.status = "failed"
            delivery.outcome = outcome
            delivery.last_error = self._safe_code(error)
            delivery.lease_token = None
            delivery.lease_expires_at = None

    async def _defer(self, claim: DeliveryClaim, delay_seconds: int, error: str) -> None:
        async with UnitOfWork(self.sessions) as uow:
            delivery = await repository.get_owned_delivery(
                uow.session,
                claim.delivery_id,
                claim.token,
                claim.fence,
                now=self.clock.now(),
            )
            if delivery is None:
                return
            delivery.status = "queued"
            delivery.outcome = "deferred"
            delivery.last_error = self._safe_code(error)
            delivery.next_attempt_at = self.clock.now() + dt.timedelta(
                seconds=max(1, delay_seconds)
            )
            delivery.lease_token = None
            delivery.lease_expires_at = None

    async def _persist_accepted(
        self, claim: DeliveryClaim, *, provider_name: str, provider_message_id: str
    ) -> None:
        async with UnitOfWork(self.sessions) as uow:
            delivery = await repository.get_owned_delivery(
                uow.session,
                claim.delivery_id,
                claim.token,
                claim.fence,
                now=self.clock.now(),
            )
            if delivery is None:
                return
            delivery.status = "sent"
            delivery.outcome = "accepted"
            delivery.provider_name = provider_name
            delivery.provider_message_id = provider_message_id[:200]
            delivery.accepted_at = self.clock.now()
            delivery.sent_at = self.clock.now()
            delivery.last_error = None
            delivery.lease_token = None
            delivery.lease_expires_at = None
            delivery.next_attempt_at = None

    async def _persist_retry(self, claim: DeliveryClaim, delay: float, error: str) -> None:
        async with UnitOfWork(self.sessions) as uow:
            delivery = await repository.get_owned_delivery(
                uow.session,
                claim.delivery_id,
                claim.token,
                claim.fence,
                now=self.clock.now(),
            )
            if delivery is None:
                return
            if delivery.attempts >= self.settings.notification_delivery_max_attempts:
                delivery.status = "failed"
                delivery.outcome = "exhausted"
                delivery.next_attempt_at = None
            else:
                delivery.status = "queued"
                delivery.outcome = "retryable_failure"
                delivery.next_attempt_at = self.clock.now() + dt.timedelta(seconds=delay)
            delivery.last_error = self._safe_code(error)
            delivery.lease_token = None
            delivery.lease_expires_at = None

    async def _persist_result(
        self,
        claim: DeliveryClaim,
        *,
        outcome: str,
        error: str,
        provider_name: str | None = None,
        provider_message_id: str | None = None,
    ) -> None:
        async with UnitOfWork(self.sessions) as uow:
            delivery = await repository.get_owned_delivery(
                uow.session,
                claim.delivery_id,
                claim.token,
                claim.fence,
                now=self.clock.now(),
            )
            if delivery is None:
                return
            delivery.status = "failed"
            delivery.outcome = outcome
            delivery.last_error = self._safe_code(error)
            if provider_name:
                delivery.provider_name = provider_name
            if provider_message_id:
                delivery.provider_message_id = provider_message_id[:200]
            delivery.lease_token = None
            delivery.lease_expires_at = None
            delivery.next_attempt_at = None

    async def _quiet_hours_delay(self) -> int | None:
        window = await self.settings_service.get_fresh("QUIET_HOURS")
        if not isinstance(window, str) or "-" not in window:
            raise SettingsConfigurationError("notification quiet hours are invalid")
        start_text, end_text = window.split("-", maxsplit=1)
        try:
            start = local_time.fromisoformat(start_text)
            end = local_time.fromisoformat(end_text)
        except ValueError as exc:
            raise SettingsConfigurationError("notification quiet hours are invalid") from exc
        now = self.clock.now().astimezone(ZoneInfo("Asia/Kolkata"))
        current = now.timetz().replace(tzinfo=None)
        quiet = start <= current < end if start < end else current >= start or current < end
        if not quiet:
            return None
        end_at = dt.datetime.combine(now.date(), end, tzinfo=ZoneInfo("Asia/Kolkata"))
        if end_at <= now:
            end_at += dt.timedelta(days=1)
        return max(1, int((end_at - now).total_seconds()))

    def _retry_delay(self, key: str, attempt: int) -> float:
        base = min(
            self.settings.notification_retry_initial_seconds
            * self.settings.notification_retry_multiplier ** max(0, attempt - 1),
            self.settings.notification_retry_max_seconds,
        )
        digest = hashlib.sha256(f"{key}:{attempt}".encode()).digest()
        fraction = int.from_bytes(digest[:8], "big") / (2**64 - 1)
        jitter = (fraction * 2 - 1) * self.settings.notification_retry_jitter_fraction
        return min(base * (1 + jitter), self.settings.notification_retry_max_seconds)

    @staticmethod
    def _safe_code(code: str) -> str:
        return code if _SAFE_PROVIDER_CODE.fullmatch(code) else "provider_error"


async def record_verified_receipt(
    sessions: async_sessionmaker[AsyncSession],
    clock: Clock,
    receipt: VerifiedReceipt,
) -> bool:
    """Persist an already-authenticated provider receipt and dedupe its event key.

    Provider-specific authenticity verification must happen before this internal
    boundary. No HTTP callback is enabled until such a verifier is approved.
    """
    from app.db.models.trust_ops import OutboxEvent

    safe_identifier = re.compile(r"^[A-Za-z0-9_.:-]{1,180}$")
    if (
        receipt.outcome != "delivered"
        or not safe_identifier.fullmatch(receipt.provider_name)
        or not safe_identifier.fullmatch(receipt.provider_event_id)
        or not safe_identifier.fullmatch(receipt.provider_message_id)
        or not receipt.operation_key
        or len(receipt.operation_key) > 255
    ):
        return False
    event_key = f"notification.receipt:{receipt.provider_name}:{receipt.provider_event_id}"
    async with UnitOfWork(sessions) as uow:
        delivery = await repository.find_delivery_operation(
            uow.session, receipt.operation_key, lock=True
        )
        if delivery is None:
            return False
        if (
            delivery.outcome == "confirmed"
            or delivery.provider_name not in (None, receipt.provider_name)
            or delivery.provider_message_id not in (None, receipt.provider_message_id)
            or delivery.channel == "in_app"
            or (
                delivery.recipient_binding_hash is not None
                and delivery.recipient_binding_hash != receipt.recipient_binding_hash
            )
            or receipt.occurred_at.tzinfo is None
            or receipt.occurred_at > clock.now()
            or (delivery.accepted_at is not None and receipt.occurred_at < delivery.accepted_at)
            or delivery.outcome in {"definitive_failure", "blocked", "exhausted"}
        ):
            return False
        inserted_event_id = await uow.session.raw.scalar(
            pg_insert(OutboxEvent)
            .values(
                id=uuid.uuid4(),
                event_key=event_key,
                event_type="notification.receipt_verified",
                aggregate_type="notification_delivery",
                aggregate_id=delivery.id,
                payload={"delivery_id": str(delivery.id)},
                status="processed",
                published_at=clock.now(),
                next_attempt_at=None,
            )
            .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
            .returning(OutboxEvent.id)
        )
        if inserted_event_id is None:
            return False
        delivery.provider_name = receipt.provider_name
        delivery.provider_message_id = receipt.provider_message_id[:200]
        delivery.outcome = "confirmed"
        delivery.status = "delivered"
        delivery.delivered_at = receipt.occurred_at
        delivery.last_error = None
        delivery.lease_token = None
        delivery.lease_expires_at = None
        delivery.next_attempt_at = None
        return True
    raise AssertionError("unreachable")
