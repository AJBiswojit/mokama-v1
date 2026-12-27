"""Fenced PostgreSQL transactional-outbox consumer for notification events."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import uuid
from typing import Any

import redis.asyncio as redis_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.security import hmac_sha256
from app.core.uow import UnitOfWork
from app.modules.notifications import repository
from app.modules.notifications.catalogue import TemplateProcessingError
from app.modules.notifications.service import NotificationService

logger = get_logger(__name__)
OUTBOX_PUBLISHER_IMPLEMENTED = True
PLANNED_POLL_SECONDS = 5


class OutboxPublisher:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        clock: Clock,
        redis: redis_asyncio.Redis,
        settings_service: Any = None,
    ) -> None:
        self.sessions = sessions
        self.settings = settings
        self.clock = clock
        self.redis = redis
        # Registry settings reader for payment-webhook completions (Prompt 15:
        # provider confirmation drives work-day PAID + job completion + Honour,
        # which must honour configured values, not registry defaults). The
        # production worker passes its shared SettingsService; test/stub
        # publishers may omit it and settlement falls back to typed defaults.
        self.settings_service = settings_service
        self.notifications = NotificationService(sessions, settings, clock)

    async def run_once(self, *, batch_size: int = 50) -> dict[str, int]:
        claims = await self._claim(batch_size)
        processed = 0
        failed = 0
        for event_id, token, fence in claims:
            try:
                published = await self._process(event_id, token, fence)
            except TemplateProcessingError as exc:
                await self._record_failure(event_id, token, fence, str(exc), permanent=True)
                failed += 1
                continue
            except Exception as exc:
                await self._record_failure(
                    event_id,
                    token,
                    fence,
                    f"transient:{type(exc).__name__}",
                    permanent=False,
                )
                failed += 1
                continue
            if published is None:
                continue
            if isinstance(published, bool):
                if published:
                    processed += 1
                continue
            notification_id, user_id, stream_seq = published
            processed += 1
            await self._publish_hint(user_id, notification_id, stream_seq)
        return {"claimed": len(claims), "processed": processed, "failed": failed}

    async def _claim(self, limit: int) -> list[tuple[uuid.UUID, uuid.UUID, int]]:
        now = self.clock.now()
        claimed: list[tuple[uuid.UUID, uuid.UUID, int]] = []
        async with UnitOfWork(self.sessions) as uow:
            exhausted = await repository.expired_exhausted_outbox(
                uow.session,
                now=now,
                max_attempts=self.settings.notification_outbox_max_attempts,
                limit=limit,
            )
            for row in exhausted:
                row.status = "failed"
                row.last_error = "outbox_attempts_exhausted"
                row.next_attempt_at = None
                row.lease_token = None
                row.lease_expires_at = None
            rows = await repository.outbox_for_claim(
                uow.session,
                now=now,
                limit=limit,
                max_attempts=self.settings.notification_outbox_max_attempts,
            )
            for row in rows:
                token = uuid.uuid4()
                row.lease_token = token
                row.fencing_token += 1
                row.lease_expires_at = now + dt.timedelta(
                    seconds=self.settings.notification_claim_lease_seconds
                )
                row.claimed_at = now
                row.last_attempt_at = now
                row.attempts += 1
                claimed.append((row.id, token, row.fencing_token))
        return claimed

    async def _process(
        self, event_id: uuid.UUID, token: uuid.UUID, fence: int
    ) -> tuple[uuid.UUID, uuid.UUID, int] | bool | None:
        async with UnitOfWork(self.sessions) as uow:
            event = await repository.get_owned_outbox(
                uow.session, event_id, token, fence, now=self.clock.now()
            )
            if event is None:
                return None
            if event.event_type in {
                "escrow.checkout_requested",
                "escrow.settlement_requested",
                "escrow.webhook",
                "escrow.capture_refund",
                "escrow.provider_capture_record",
                "escrow.provider_settlement_record",
                "escrow.hold_requested",
            }:
                event_type = event.event_type
            else:
                event_type = None
        if event_type is not None:
            return await self._payment_event(event_id, token, fence, event_type)
        async with UnitOfWork(self.sessions) as uow:
            event = await repository.get_owned_outbox(
                uow.session, event_id, token, fence, now=self.clock.now()
            )
            if event is None:
                return None
            result = await self.notifications.materialize_outbox_event(
                uow.session,
                event_key=event.event_key,
                event_type=event.event_type,
                aggregate_id=event.aggregate_id,
                payload=event.payload,
            )
            event.status = "processed"
            event.published_at = self.clock.now()
            event.lease_token = None
            event.lease_expires_at = None
            event.next_attempt_at = None
            event.last_error = None
            return result
        raise AssertionError("unreachable")

    async def _payment_event(
        self, event_id: uuid.UUID, token: uuid.UUID, fence: int, event_type: str
    ) -> bool | None:
        from app.modules.payments import dispatcher

        action = None
        terminal = False
        async with UnitOfWork(self.sessions) as uow:
            event = await repository.get_owned_outbox(
                uow.session, event_id, token, fence, now=self.clock.now()
            )
            if event is None:
                return None
            if event_type == "escrow.webhook":
                terminal = await dispatcher.inbox(
                    uow.session, event, self.clock.now(), settings=self.settings_service
                )
            elif event_type == "escrow.capture_refund":
                await dispatcher.capture_refund(uow.session, event, self.clock.now())
                terminal = True
            else:
                action = await dispatcher.prepare(uow.session, event, self.clock.now())
                terminal = action is None
            if terminal:
                event.status = "processed"
                event.published_at = self.clock.now()
                event.lease_token = None
                event.lease_expires_at = None
                event.next_attempt_at = None
                event.last_error = None
            elif event_type == "escrow.webhook":
                event.lease_token = None
                event.lease_expires_at = None
                event.next_attempt_at = self.clock.now() + dt.timedelta(minutes=5)
        if terminal:
            return True
        if action is None:
            return None
        if action.get("kind") == "defer":
            async with UnitOfWork(self.sessions) as uow:
                event = await repository.get_owned_outbox(
                    uow.session, event_id, token, fence, now=self.clock.now()
                )
                if event is None:
                    return None
                event.status = "pending"
                event.next_attempt_at = action["until"]
                event.attempts = 0
                event.last_error = "provider_verified_payout_account_required"
                event.lease_token = None
                event.lease_expires_at = None
            return False
        try:
            evidence = await dispatcher.external(action, self.settings, self.clock)
        except Exception:
            async with UnitOfWork(self.sessions) as uow:
                event = await repository.get_owned_outbox(
                    uow.session, event_id, token, fence, now=self.clock.now()
                )
                if event is not None:
                    await dispatcher.uncertain(uow.session, action, self.clock.now())
            raise
        async with UnitOfWork(self.sessions) as uow:
            event = await repository.get_owned_outbox(
                uow.session, event_id, token, fence, now=self.clock.now()
            )
            if event is None:
                return None
            await dispatcher.finish(uow.session, event, action, evidence, self.clock.now())
            event.status = "processed"
            event.published_at = self.clock.now()
            event.lease_token = None
            event.lease_expires_at = None
            event.next_attempt_at = None
            event.last_error = None
        return True

    async def _record_failure(
        self,
        event_id: uuid.UUID,
        token: uuid.UUID,
        fence: int,
        error_code: str,
        *,
        permanent: bool,
    ) -> None:
        now = self.clock.now()
        async with UnitOfWork(self.sessions) as uow:
            event = await repository.get_owned_outbox(uow.session, event_id, token, fence, now=now)
            if event is None:
                return
            exhausted = event.attempts >= self.settings.notification_outbox_max_attempts
            if permanent or exhausted:
                event.status = "failed"
                event.next_attempt_at = None
                event.last_error = error_code[:120]
            else:
                event.status = "pending"
                event.next_attempt_at = now + dt.timedelta(
                    seconds=self._retry_delay(event.event_key, event.attempts)
                )
                event.last_error = error_code[:120]
            event.lease_token = None
            event.lease_expires_at = None
            logger.error(
                "notification_outbox_processing_failed",
                event_id=str(event.id),
                attempts=event.attempts,
                terminal=event.status == "failed",
                error_code=event.last_error,
            )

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

    async def _publish_hint(
        self, user_id: uuid.UUID, notification_id: uuid.UUID, stream_seq: int
    ) -> None:
        digest = hmac_sha256(
            self.settings.app_secret.get_secret_value(), f"notification-stream:{user_id}"
        )
        try:
            await self.redis.publish(
                f"mokama:notifications:stream:{digest}",
                f"{notification_id}:{stream_seq}",
            )
        except Exception as exc:
            logger.warning(
                "notification_stream_wakeup_unavailable",
                error_type=type(exc).__name__,
            )


async def start_publisher(ctx: dict[str, Any]) -> None:
    """Run the existing publisher loop; PostgreSQL remains the durable source."""
    publisher: OutboxPublisher = ctx["notification_outbox_publisher"]
    while True:
        await publisher.run_once()
        await asyncio.sleep(PLANNED_POLL_SECONDS)


def describe() -> dict[str, Any]:
    return {
        "implemented": OUTBOX_PUBLISHER_IMPLEMENTED,
        "detail": "Prompt 07 outbox publisher exists; API has no worker heartbeat",
        "planned_poll_seconds": PLANNED_POLL_SECONDS,
        "claim_strategy": "postgresql_for_update_skip_locked",
        "durable_source": "outbox_events",
    }
