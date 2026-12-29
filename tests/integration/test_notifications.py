"""Prompt 07 inbox, outbox, delivery and trusted receipt integration coverage."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import redis.asyncio as redis_asyncio
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.errors import Forbidden
from app.core.i18n import t
from app.core.pagination import CursorCodec, InvalidCursor
from app.core.security import generate_token, hmac_sha256
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession, PhoneChangeRequest, User
from app.db.models.trust_ops import (
    Notification,
    NotificationDelivery,
    NotificationPreference,
    OutboxEvent,
)
from app.main import create_app
from app.modules.admin_console.recovery import DatabaseNoticeEvidenceReader
from app.modules.auth.router import current_user, current_user_restricted
from app.modules.auth.tokens import issue_access
from app.modules.notifications import router as notification_router
from app.modules.notifications.catalogue import (
    ALL_TYPES,
    REQUIRED_TYPES,
    render_template,
    validate_catalogue_completeness,
)
from app.modules.notifications.channels import UnsupportedAudienceError, effective_channels
from app.modules.notifications.delivery import DeliveryWorker, record_verified_receipt
from app.modules.notifications.providers.base import SubmissionResult, VerifiedReceipt
from app.modules.notifications.service import NotificationService
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.payments.service import declare_external_payment, respond_external_payment
from app.modules.scheduler.handlers import production_registry
from app.workers.outbox_publisher import OutboxPublisher
from app.workers.scheduler_loop import SchedulerEngine
from fastapi import FastAPI
from sqlalchemy import select
from starlette.requests import Request

from tests.integration.test_honour_engine import add_assignment, add_user, add_workday

pytestmark = pytest.mark.integration


class QuotaSettings:
    async def get_fresh(self, key: str) -> Any:
        if key == "QUIET_HOURS":
            return "21:00-07:00"
        if key.endswith("USER_DAILY_CAP"):
            return 10
        if key.endswith("GLOBAL_DAILY_CAP"):
            return 1_000
        if key.endswith("DAILY_SPEND_CAP_PAISE"):
            return 100_000
        raise AssertionError(key)


class AcceptingAdapter:
    provider_name = "fake-sms"
    test_only = True
    timeout_seconds = 2

    async def estimate_cost_paise(self, *, channel: str, body: str) -> int:
        assert channel == "sms" and body
        return 25

    async def submit(
        self,
        *,
        channel: str,
        recipient: str,
        title: str,
        body: str,
        operation_key: str,
    ) -> SubmissionResult:
        assert channel == "sms" and recipient.startswith("+91")
        assert title and body and operation_key
        return SubmissionResult(
            accepted=True,
            provider_name=self.provider_name,
            provider_message_id="msg-test",
        )


async def _add_user(sessions: Any, user_id: uuid.UUID, phone: str) -> User:
    async with UnitOfWork(sessions) as uow:
        user = User(
            id=user_id,
            phone_e164=phone,
            phone_verified_at=dt.datetime(2026, 12, 9, 12, tzinfo=dt.UTC),
            language="or",
        )
        uow.session.raw.add(user)
        await uow.session.flush()
        return user
    raise AssertionError("unreachable")


def _notification(
    user_id: uuid.UUID,
    *,
    notification_type: str = "account_approved",
    sequence: int = 1,
    entity_id: uuid.UUID | None = None,
) -> Notification:
    return Notification(
        user_id=user_id,
        notification_type=notification_type,
        title_code=f"notification.{notification_type}.title",
        body_code=f"notification.{notification_type}.body",
        params={},
        entity_type="phone-recoveries" if entity_id else None,
        entity_id=entity_id,
        dedupe_key=f"test:{user_id}:{sequence}",
        language="or",
        template_version=1,
        rendered_title="ସୁରକ୍ଷା ଅଦ୍ୟତନ",
        rendered_body="ଆପଣଙ୍କ ଖାତାରେ ଏକ ଅଦ୍ୟତନ ଅଛି।",
        stream_seq=sequence,
    )


async def test_catalogue_channel_policy_and_inbox_service(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
) -> None:
    validate_catalogue_completeness()
    # Prompt 09 adds the admin-only scheduler_action_failed alert type; Prompt 10
    # adds job_expired (job_cancelled already existed and is now reason-aware);
    # Prompt 11 adds the batched interest_batch_summary; Prompt 12 adds the
    # request/booking lifecycle notices: four request outcomes plus the two
    # notices withdrawal and reopening need (request_withdrawn, job_reopened);
    # Prompt 13 adds the external_payment_update status notice; Prompt 15's
    # targeted corrections add early_finish_requested/decided (+2); Prompt 17
    # adds the dispute_message party-message template (+1 required).
    assert len(REQUIRED_TYPES) == 48
    # 48 required messages + the optional/admin-only types:
    # honour_appeal_decided, profile_change_decided, recovery_completed,
    # recovery_old_phone_notice, recovery_review_rejected,
    # verification_document_decided.
    assert len(ALL_TYPES) == 54  # +dispute_decided (admin-only) in Prompt 17
    assert render_template("account_approved", "xx", {"role": "worker"}).language == "en"
    assert "worker" in render_template("account_approved", "en", {"role": "worker"}).body
    with pytest.raises(ValueError):
        render_template("account_approved", "en", {"role": "administrator"})
    with pytest.raises(ValueError, match="parameters do not match schema"):
        render_template("account_approved", "en", {})
    with pytest.raises(ValueError, match="invalid notification parameter"):
        render_template("account_approved", "en", {"role": 7})
    with pytest.raises(UnsupportedAudienceError):
        effective_channels("dispute_sla_24h", {}, email_verified=False)
    assert effective_channels("recovery_old_phone_notice", {}, email_verified=False) == (
        "in_app",
        "sms",
    )
    assert effective_channels("payment_released", {}, email_verified=True) == ("in_app",)
    assert effective_channels(
        "payment_released",
        {("sms", "payment_released"): True, ("email", "payment_released"): True},
        email_verified=True,
    ) == ("in_app", "sms", "email")
    user_id = uuid.uuid4()
    user = await _add_user(sessionmaker, user_id, "+916000000301")
    service = NotificationService(sessionmaker, test_settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add_all(
            [_notification(user.id, sequence=1), _notification(user.id, sequence=2)]
        )
    listing = await service.list_for_user(user_id, cursor_token=None, requested_limit=20)
    assert listing["unread_count"] == 2
    assert listing["items"][0]["language"] == "or"
    assert set(listing["items"][0]) == {
        "id",
        "type",
        "title",
        "body",
        "language",
        "template_version",
        "role_context",
        "entity_type",
        "entity_id",
        "created_at",
        "read_at",
        "stream_seq",
    }
    first_page = await service.list_for_user(user_id, cursor_token=None, requested_limit=1)
    assert first_page["has_more"] is True and first_page["next_cursor"]
    second_page = await service.list_for_user(
        user_id, cursor_token=first_page["next_cursor"], requested_limit=1
    )
    assert first_page["items"][0]["id"] != second_page["items"][0]["id"]
    other_user = await _add_user(sessionmaker, uuid.uuid4(), "+916000000399")
    assert (await service.list_for_user(other_user.id, cursor_token=None, requested_limit=20))[
        "items"
    ] == []
    with pytest.raises(InvalidCursor):
        await service.list_for_user(
            other_user.id, cursor_token=first_page["next_cursor"], requested_limit=1
        )
    notification_id = uuid.UUID(listing["items"][0]["id"])
    first = await service.mark_read(user_id, notification_id)
    again = await service.mark_read(user_id, notification_id)
    assert first["read_at"] == again["read_at"]
    assert await service.mark_all_read(user_id) == {"updated": 1}
    assert await service.mark_all_read(user_id) == {"updated": 0}
    preferences = await service.get_preferences(user_id)
    assert any(item["channel"] == "in_app" and item["enabled"] for item in preferences["items"])
    updated = await service.update_preferences(
        user_id,
        [{"channel": "sms", "event_class": "account_approved", "enabled": True}],
    )
    assert updated["items"][0]["enabled"] is True
    with pytest.raises(Forbidden):
        await service.mark_read(uuid.uuid4(), uuid.uuid4())


async def test_inbox_router_uses_authenticated_owner_and_explicit_preferences(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
) -> None:
    user_id = uuid.uuid4()
    user = await _add_user(sessionmaker, user_id, "+916000000302")
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(_notification(user_id))
    app = create_app(test_settings)
    auth_session = AuthSession(id=uuid.uuid4(), user_id=user_id)
    app.dependency_overrides[current_user] = lambda: (user, auth_session, [])
    # Inbox read-back accepts restricted authentication (Prompt 18 suspended
    # projection); the override mirrors the ordinary-session shape.
    app.dependency_overrides[current_user_restricted] = lambda: (user, auth_session, [])
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        listing = await client.get("/api/v1/me/notifications")
        assert listing.status_code == 200
        notification_id = listing.json()["items"][0]["id"]
        assert listing.json()["unread_count"] == 1
        response = await client.post(f"/api/v1/me/notifications/{notification_id}/read")
        assert response.status_code == 200
        assert (await client.post("/api/v1/me/notifications/read-all")).json() == {"updated": 0}
        prefs = await client.get("/api/v1/me/notification-preferences")
        assert prefs.status_code == 200
        saved = await client.patch(
            "/api/v1/me/notification-preferences",
            json={
                "changes": [
                    {"channel": "whatsapp", "event_class": "payment_released", "enabled": True}
                ]
            },
        )
        assert saved.status_code == 200
        invalid_preference = await client.patch(
            "/api/v1/me/notification-preferences",
            headers={"Accept-Language": "hi-IN, en;q=0.5"},
            json={
                "changes": [
                    {"channel": "in_app", "event_class": "payment_released", "enabled": False}
                ]
            },
        )
        assert invalid_preference.status_code == 422
        assert invalid_preference.json()["error"]["message"] == t("error.validation_failed", "hi")
        missing = await client.post(f"/api/v1/me/notifications/{uuid.uuid4()}/read")
        assert missing.status_code == 404
    app.dependency_overrides.clear()


async def test_outbox_publisher_materializes_once_and_fails_unknown_events(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    user_id = uuid.uuid4()
    await _add_user(sessionmaker, user_id, "+916000000303")
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add_all(
            [
                OutboxEvent(
                    event_key=f"approval:{user_id}",
                    event_type="account_approved",
                    aggregate_type="user",
                    aggregate_id=user_id,
                    payload={
                        "user_id": str(user_id),
                        "role": "worker",
                        "state": "active",
                        "language": "or",
                    },
                ),
                OutboxEvent(
                    event_key=f"unknown:{user_id}",
                    event_type="unknown.notification.event",
                    aggregate_type="user",
                    aggregate_id=user_id,
                    payload={"user_id": str(user_id)},
                ),
            ]
        )
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    try:
        publisher = OutboxPublisher(sessionmaker, test_settings, frozen_clock, redis_client)
        result = await publisher.run_once(batch_size=5)
        assert result == {"claimed": 2, "processed": 1, "failed": 1}
        async with UnitOfWork(sessionmaker) as uow:
            notifications = list(
                (
                    await uow.session.raw.scalars(
                        select(Notification).where(Notification.user_id == user_id)
                    )
                ).all()
            )
            status_rows = (
                await uow.session.raw.execute(select(OutboxEvent.event_type, OutboxEvent.status))
            ).all()
            statuses: dict[str, str] = {str(row[0]): str(row[1]) for row in status_rows}
        assert len(notifications) == 1
        assert notifications[0].language == "or"
        assert notifications[0].role_context == "worker"
        assert notifications[0].rendered_body is not None
        assert statuses["unknown.notification.event"] == "failed"
    finally:
        await redis_client.aclose()


async def test_prompt13_payment_outbox_materializes_real_localized_lifecycle_events(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    """Publish payment intents produced by declaration, response, and expiry services."""
    from app.db.models.work import WorkDay

    now = frozen_clock.now()
    expected: list[tuple[uuid.UUID, str, str]] = []

    class SchedulerRedis:
        async def set(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

    for language, decision in (("en", "confirm"), ("hi", "contest"), ("or", "expire")):
        employer, worker, job_id, assignment_id, day_id = (uuid.uuid4() for _ in range(5))
        await add_user(sessionmaker, employer, roles=("employer",))
        await add_user(sessionmaker, worker, roles=("worker",))
        async with UnitOfWork(sessionmaker) as uow:
            for user_id in (employer, worker):
                user = await uow.session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                assert user is not None
                user.language = language
        await add_assignment(
            sessionmaker,
            assignment_id=assignment_id,
            job_id=job_id,
            worker_id=worker,
            employer_id=employer,
            accepted_at=now - dt.timedelta(hours=3),
            payment_mode="RECORD_ONLY",
            status="booked",
        )
        await add_workday(
            sessionmaker,
            day_id=day_id,
            assignment_id=assignment_id,
            job_id=job_id,
            start=now - dt.timedelta(hours=6),
            end=now - dt.timedelta(hours=1),
        )
        async with UnitOfWork(sessionmaker) as uow:
            workday = await uow.session.scalar(
                select(WorkDay).where(WorkDay.id == day_id).with_for_update()
            )
            assert workday is not None
            workday.status = "APPROVED"
            workday.payment_state = "DUE"
            workday.approved_at = now
            workday.approved_by = "employer"
            workday.work_finished_at = now
        async with UnitOfWork(sessionmaker) as uow:
            declaration = await declare_external_payment(
                uow.session,
                actor_id=employer,
                unit_id=day_id,
                unit_type="work_day",
                body=ExternalDeclarationCreate(
                    amount_paise=2_500, method="EXTERNAL_UPI", masked_reference="****23"
                ),
                now=now,
            )
        declaration_id = uuid.UUID(str(declaration["id"]))
        expected.append((worker, language, "declared"))
        if decision in {"confirm", "contest"}:
            async with UnitOfWork(sessionmaker) as uow:
                await respond_external_payment(
                    uow.session,
                    actor_id=worker,
                    declaration_id=declaration_id,
                    decision=decision,
                    now=now + dt.timedelta(minutes=1),
                )
            expected.append(
                (
                    employer,
                    language,
                    "partially_confirmed" if decision == "confirm" else "contested",
                )
            )
        else:
            expected.extend([(worker, language, "expired"), (employer, language, "expired")])

    frozen_clock.advance(days=1, seconds=1)
    stats = await SchedulerEngine(
        sessionmaker,
        test_settings,
        frozen_clock,
        SchedulerRedis(),  # type: ignore[arg-type]
        production_registry(),
    ).tick()
    assert stats["executed"] >= 1

    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    try:
        publisher = OutboxPublisher(sessionmaker, test_settings, frozen_clock, redis_client)
        published = await publisher.run_once(batch_size=20)
        assert published["claimed"] == published["processed"] == len(expected) == 7
        async with UnitOfWork(sessionmaker) as uow:
            notices = (
                (
                    await uow.session.execute(
                        select(Notification).where(
                            Notification.notification_type == "external_payment_update"
                        )
                    )
                )
                .scalars()
                .all()
            )
            payment_outbox = (
                (
                    await uow.session.execute(
                        select(OutboxEvent).where(OutboxEvent.event_type.like("external_payment.%"))
                    )
                )
                .scalars()
                .all()
            )
            assert len(payment_outbox) == 7
            assert all(item.status == "processed" for item in payment_outbox)
            assert all(set(item.payload) == {"user_id", "update_kind"} for item in payment_outbox)
            assert all("****23" not in repr(item.payload) for item in payment_outbox)
        actual = sorted((item.user_id, item.language, item.rendered_body) for item in notices)
        from app.modules.notifications.catalogue import EXTERNAL_PAYMENT_UPDATE_LABELS

        wanted = sorted(
            (user_id, language, EXTERNAL_PAYMENT_UPDATE_LABELS[language][kind])
            for user_id, language, kind in expected
        )
        assert actual == wanted
        assert all(item.params == {} for item in notices)
        assert {item.language for item in notices} == {"en", "hi", "or"}
        assert not any(
            item.notification_type in {"booking_funded", "payment_released"} for item in notices
        )
    finally:
        await redis_client.aclose()


async def test_delivery_submission_and_verified_receipt(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
) -> None:
    user_id = uuid.uuid4()
    await _add_user(sessionmaker, user_id, "+916000000304")
    delivery_id = uuid.uuid4()
    notification_id = uuid.uuid4()
    recipient_hash = hmac_sha256(
        test_settings.otp_hmac_secret.get_secret_value(),
        "notification-recipient:sms:+916000000304",
    )
    async with UnitOfWork(sessionmaker) as uow:
        notification = _notification(user_id)
        notification.id = notification_id
        uow.session.raw.add(notification)
        uow.session.raw.add(
            NotificationPreference(
                user_id=user_id,
                channel="sms",
                event_class="account_approved",
                enabled=True,
            )
        )
        uow.session.raw.add(
            NotificationDelivery(
                id=delivery_id,
                notification_id=notification_id,
                channel="sms",
                status="queued",
                operation_key=f"notification:{notification_id}:sms",
                recipient_binding_hash=recipient_hash,
            )
        )
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    try:
        worker = DeliveryWorker(
            sessionmaker,
            test_settings,
            frozen_clock,
            redis_client,
            QuotaSettings(),
            adapters={"sms": AcceptingAdapter()},
        )
        assert await worker.run_once() == {
            "claimed": 1,
            "submitted": 1,
            "deferred": 0,
            "blocked": 0,
        }
        async with UnitOfWork(sessionmaker) as uow:
            delivery = await uow.session.raw.get(NotificationDelivery, delivery_id)
            assert delivery is not None
            assert delivery.status == "sent" and delivery.outcome == "accepted"
            message_id = delivery.provider_message_id
            operation_key = delivery.operation_key
        assert message_id is not None
        receipt = VerifiedReceipt(
            provider_name="fake-sms",
            provider_event_id=f"evt-{uuid.uuid4().hex}",
            operation_key=operation_key,
            provider_message_id=message_id,
            recipient_binding_hash=recipient_hash,
            outcome="delivered",
            occurred_at=frozen_clock.now(),
        )
        assert not await record_verified_receipt(
            sessionmaker, frozen_clock, replace(receipt, recipient_binding_hash="c" * 64)
        )
        assert not await record_verified_receipt(
            sessionmaker, frozen_clock, replace(receipt, operation_key=f"wrong:{operation_key}")
        )
        assert not await record_verified_receipt(
            sessionmaker,
            frozen_clock,
            replace(receipt, occurred_at=frozen_clock.now() - dt.timedelta(seconds=1)),
        )
        assert await record_verified_receipt(sessionmaker, frozen_clock, receipt)
        assert not await record_verified_receipt(
            sessionmaker,
            frozen_clock,
            VerifiedReceipt(
                provider_name=receipt.provider_name,
                provider_event_id=receipt.provider_event_id,
                operation_key=receipt.operation_key,
                provider_message_id="different-message-id",
                recipient_binding_hash=receipt.recipient_binding_hash,
                outcome="delivered",
                occurred_at=receipt.occurred_at,
            ),
        )
        async with UnitOfWork(sessionmaker) as uow:
            delivery = await uow.session.raw.get(NotificationDelivery, delivery_id)
            assert delivery is not None
            assert (delivery.status, delivery.outcome) == ("delivered", "confirmed")
        assert not await record_verified_receipt(sessionmaker, frozen_clock, receipt)
    finally:
        await redis_client.aclose()


async def test_database_recovery_reader_requires_receipt_bound_to_old_identity(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: FrozenClock,
) -> None:
    user_id = uuid.uuid4()
    request_id = uuid.uuid4()
    await _add_user(sessionmaker, user_id, "+916000000305")
    identity_hash = "a" * 64
    notification = _notification(
        user_id, notification_type="recovery_old_phone_notice", entity_id=request_id
    )
    notification.id = uuid.uuid4()
    operation_key = f"recovery.old_phone_notice_requested:{request_id}"
    message_id = f"recovery-{uuid.uuid4().hex}"
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            PhoneChangeRequest(
                id=request_id,
                user_id=user_id,
                masked_target="+91******0305",
                target_phone_hmac="b" * 64,
                state="approved",
                expires_at=frozen_clock.now() + dt.timedelta(days=3),
                old_identity_hash=identity_hash,
            )
        )
        uow.session.raw.add(notification)
        uow.session.raw.add(
            NotificationDelivery(
                notification_id=notification.id,
                channel="sms",
                status="sent",
                operation_key=operation_key,
                outcome="accepted",
                provider_name="fake-sms",
                provider_message_id=message_id,
                recipient_binding_hash=identity_hash,
                accepted_at=frozen_clock.now(),
            )
        )
    reader = DatabaseNoticeEvidenceReader()
    async with UnitOfWork(sessionmaker) as uow:
        assert await reader.confirmed(uow.session, request_id) is None
    assert await record_verified_receipt(
        sessionmaker,
        frozen_clock,
        VerifiedReceipt(
            provider_name="fake-sms",
            provider_event_id=f"recovery-event-{uuid.uuid4().hex}",
            operation_key=operation_key,
            provider_message_id=message_id,
            recipient_binding_hash=identity_hash,
            outcome="delivered",
            occurred_at=frozen_clock.now(),
        ),
    )
    async with UnitOfWork(sessionmaker) as uow:
        evidence = await reader.confirmed(uow.session, request_id)
        assert evidence is not None
        assert evidence.request_id == request_id
        assert evidence.original_identity_hash == identity_hash
        assert evidence.outcome == "delivered"


async def test_sse_replays_from_database_and_releases_session_lease(
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, session_id = uuid.uuid4(), uuid.uuid4()
    user = User(id=user_id, phone_e164="+916000000306")
    auth_session = AuthSession(id=session_id, user_id=user_id)
    notification = _notification(user_id, sequence=1)
    notification.created_at = frozen_clock.now()

    class StreamService:
        cursor_codec = CursorCodec(
            test_settings.app_secret.get_secret_value(),
            ttl_seconds=test_settings.pagination_cursor_ttl_seconds,
        )

        async def stream_position(self, owner_id: uuid.UUID) -> int:
            assert owner_id == user_id
            return 0

        async def stream_after(
            self, owner_id: uuid.UUID, sequence: int, *, limit: int
        ) -> list[Notification]:
            assert owner_id == user_id and sequence == 0 and limit <= 100
            return [notification]

        _public_item = staticmethod(NotificationService._public_item)

    class LiveAuth:
        async def authenticate_access(self, token: str) -> tuple[User, AuthSession, list[Any]]:
            assert token == "live-session-token"
            return user, auth_session, []

    app = FastAPI()
    app.state.settings = test_settings
    app.state.clock = frozen_clock
    app.state.redis = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    app.state.notification_service = StreamService()
    request = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/v1/me/stream",
            "raw_path": b"/api/v1/me/stream",
            "query_string": b"",
            "headers": [(b"authorization", b"Bearer live-session-token")],
            "client": ("test", 12345),
            "server": ("test", 80),
            "app": app,
            "router": app.router,
        }
    )
    request.is_disconnected = AsyncMock(side_effect=[False, True])  # type: ignore[method-assign]
    monkeypatch.setattr(notification_router, "_runtime", lambda _request: LiveAuth())
    response = await notification_router.stream_notifications(
        request, (user, auth_session, []), None
    )
    try:
        chunks = [chunk async for chunk in response.body_iterator]
        body = b"".join(
            chunk.encode() if isinstance(chunk, str) else bytes(chunk) for chunk in chunks
        )
        assert b"event: notification" in body and b"stream_seq" in body
        digest = hmac_sha256(
            test_settings.app_secret.get_secret_value(), f"notification-stream:{user_id}"
        )
        assert await app.state.redis.get(f"mokama:notifications:stream-lease:{digest}") is None
    finally:
        await app.state.redis.aclose()


@pytest.mark.parametrize(
    ("now", "expected_outcome"),
    [
        (dt.datetime(2026, 12, 9, 15, 30, tzinfo=dt.UTC), "deferred"),  # 21:00 included
        (dt.datetime(2026, 12, 9, 1, 30, tzinfo=dt.UTC), "blocked"),  # 07:00 excluded
        (dt.datetime(2026, 12, 9, 1, 29, 59, tzinfo=dt.UTC), "deferred"),  # 06:59:59
    ],
)
async def test_noncritical_sms_quiet_hour_boundaries_are_kolkata_local(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
    now: dt.datetime,
    expected_outcome: str,
) -> None:
    frozen_clock.set(now)
    user_id = uuid.uuid4()
    await _add_user(sessionmaker, user_id, "+916000000307")
    notification_id = uuid.uuid4()
    binding = hmac_sha256(
        test_settings.otp_hmac_secret.get_secret_value(),
        "notification-recipient:sms:+916000000307",
    )
    async with UnitOfWork(sessionmaker) as uow:
        notification = _notification(user_id, notification_type="request_received")
        notification.id = notification_id
        uow.session.raw.add(notification)
        uow.session.raw.add(
            NotificationPreference(
                user_id=user_id,
                channel="sms",
                event_class="request_received",
                enabled=True,
            )
        )
        uow.session.raw.add(
            NotificationDelivery(
                notification_id=notification_id,
                channel="sms",
                status="queued",
                operation_key=f"notification:{notification_id}:sms",
                recipient_binding_hash=binding,
            )
        )
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    try:
        worker = DeliveryWorker(
            sessionmaker,
            test_settings,
            frozen_clock,
            redis_client,
            QuotaSettings(),
            adapters={},
        )
        result = await worker.run_once()
        if expected_outcome == "deferred":
            assert result["deferred"] == 1 and result["blocked"] == 0
        else:
            assert result["blocked"] == 1 and result["deferred"] == 0
        async with UnitOfWork(sessionmaker) as uow:
            delivery = await uow.session.raw.scalar(
                select(NotificationDelivery).where(
                    NotificationDelivery.notification_id == notification_id
                )
            )
            assert delivery is not None
            assert delivery.outcome == expected_outcome
            if expected_outcome == "deferred":
                assert delivery.status == "queued"
                assert delivery.attempts == 0
                assert delivery.next_attempt_at is not None
                assert delivery.next_attempt_at > frozen_clock.now()
    finally:
        await redis_client.aclose()


async def test_historical_notification_keeps_its_rendered_snapshot(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
) -> None:
    user_id = uuid.uuid4()
    await _add_user(sessionmaker, user_id, "+916000000398")
    notification = _notification(user_id)
    notification.rendered_title = "Frozen title from the original catalogue"
    notification.rendered_body = "Frozen body with original wording."
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(notification)
    # Simulate later catalogue/schema changes: historical display must use only
    # the immutable rendered snapshot, not these obsolete codes or params.
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get(Notification, notification.id)
        assert row is not None
        row.title_code = "retired.catalogue.title"
        row.body_code = "retired.catalogue.body"
        row.params = {"role": "obsolete-value"}
    service = NotificationService(sessionmaker, test_settings, frozen_clock)
    listing = await service.list_for_user(user_id, cursor_token=None, requested_limit=20)
    assert listing["items"][0]["title"] == "Frozen title from the original catalogue"
    assert listing["items"][0]["body"] == "Frozen body with original wording."


async def test_notification_routes_use_real_access_token_on_mokama_app(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
) -> None:
    user_id, session_id = uuid.uuid4(), uuid.uuid4()
    await _add_user(sessionmaker, user_id, "+916000000397")
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            AuthSession(
                id=session_id,
                user_id=user_id,
                family_id=uuid.uuid4(),
                token_hash=f"auth-token-hash:{session_id}",
                auth_method="otp",
                issued_at=frozen_clock.now(),
                expires_at=frozen_clock.now() + dt.timedelta(days=1),
            )
        )
        notification = _notification(user_id, sequence=1)
        uow.session.raw.add(notification)
        await uow.session.flush()
        notification_id = notification.id
    app_settings = test_settings.model_copy(update={"jwt_secrets": [generate_token()]})
    token = issue_access(
        app_settings,
        user_id=user_id,
        session_id=session_id,
        roles=[],
        now=frozen_clock.now(),
    )
    app = create_app(app_settings, clock=frozen_clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://mokama.test"
        ) as client,
    ):
        headers = {"Authorization": f"Bearer {token}"}
        listing = await client.get("/api/v1/me/notifications", headers=headers)
        assert listing.status_code == 200
        assert listing.json()["items"][0]["id"] == str(notification_id)
        assert listing.headers["cache-control"] == "no-store"
        read = await client.post(
            f"/api/v1/me/notifications/{notification_id}/read", headers=headers
        )
        assert read.status_code == 200 and read.json()["read_at"]
        preferences = await client.get("/api/v1/me/notification-preferences", headers=headers)
        assert preferences.status_code == 200
        updated = await client.patch(
            "/api/v1/me/notification-preferences",
            headers=headers,
            json={
                "changes": [{"channel": "sms", "event_class": "account_approved", "enabled": True}]
            },
        )
        assert updated.status_code == 200
        unauthorized = await client.get("/api/v1/me/notifications")
        assert unauthorized.status_code == 401
