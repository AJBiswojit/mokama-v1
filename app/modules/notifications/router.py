"""Authenticated notification inbox, preferences and replayable SSE routes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.errors import RateLimited, ServiceUnavailable
from app.core.security import hmac_sha256
from app.modules.auth.router import Current, RestrictedCurrent, _runtime
from app.modules.notifications.service import NotificationService

router = APIRouter(tags=["notifications"])
_RELEASE_LEASE = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('del', KEYS[1]) else return 0 end"
)
_RENEW_LEASE = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('expire', KEYS[1], 60) else return 0 end"
)


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PreferenceChange(StrictBody):
    channel: Literal["in_app", "sms", "whatsapp", "email"]
    event_class: str = Field(min_length=1, max_length=80)
    enabled: bool


class PreferencesPatch(StrictBody):
    changes: list[PreferenceChange] = Field(min_length=1, max_length=176)


def service(request: Request) -> NotificationService:
    existing = getattr(request.app.state, "notification_service", None)
    if existing is None:
        existing = NotificationService(
            request.app.state.sessionmaker,
            request.app.state.settings,
            request.app.state.clock,
        )
        request.app.state.notification_service = existing
    return existing


Svc = Annotated[NotificationService, Depends(service)]


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"


@router.get("/me/notifications")
async def list_notifications(
    principal: RestrictedCurrent,
    svc: Svc,
    response: Response,
    cursor: str | None = Query(default=None, max_length=512),
    limit: int | None = Query(default=None, ge=1),
) -> dict[str, object]:
    _private(response)
    return await svc.list_for_user(
        principal[0].id,
        cursor_token=cursor,
        requested_limit=limit,
        restricted_session=principal[1].restricted,
    )


@router.post("/me/notifications/{notification_id}/read")
async def mark_read(
    notification_id: uuid.UUID,
    principal: RestrictedCurrent,
    svc: Svc,
    response: Response,
) -> dict[str, str]:
    _private(response)
    return await svc.mark_read(
        principal[0].id,
        notification_id,
        restricted_session=principal[1].restricted,
    )


@router.post("/me/notifications/read-all")
async def mark_all_read(
    principal: RestrictedCurrent,
    svc: Svc,
    response: Response,
) -> dict[str, int]:
    _private(response)
    return await svc.mark_all_read(principal[0].id, restricted_session=principal[1].restricted)


@router.get("/me/notification-preferences")
async def get_preferences(principal: Current, svc: Svc, response: Response) -> dict[str, object]:
    _private(response)
    return await svc.get_preferences(principal[0].id)


@router.patch("/me/notification-preferences")
async def patch_preferences(
    body: PreferencesPatch,
    principal: Current,
    svc: Svc,
    response: Response,
) -> dict[str, object]:
    _private(response)
    return await svc.update_preferences(
        principal[0].id,
        [item.model_dump() for item in body.changes],
    )


@router.get("/me/stream")
async def stream_notifications(
    request: Request,
    principal: Current,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    user_id = principal[0].id
    settings = request.app.state.settings
    clock = request.app.state.clock
    svc = service(request)
    stream_filters = {"purpose": "notification-stream"}
    if last_event_id:
        cursor = svc.cursor_codec.decode_stream(
            last_event_id,
            now=clock.now(),
            caller=str(user_id),
            filters=stream_filters,
        )
        starting_sequence = cursor.sequence
    else:
        # The initial connection starts at the current head; the inbox listing is
        # the authoritative initial backlog. Reconnects use the signed event ID.
        starting_sequence = await svc.stream_position(user_id)

    token = request.headers.get("authorization", "")
    if not token.startswith("Bearer "):
        raise ServiceUnavailable(details={"reason": "stream_auth_unavailable"})
    access_token = token[7:]
    redis_client = request.app.state.redis
    channel_digest = hmac_sha256(
        settings.app_secret.get_secret_value(), f"notification-stream:{user_id}"
    )
    lease_key = f"mokama:notifications:stream-lease:{channel_digest}"
    lease_token = uuid.uuid4().hex
    try:
        acquired = await redis_client.set(lease_key, lease_token, nx=True, ex=60)
    except Exception as exc:
        raise ServiceUnavailable(details={"reason": "stream_unavailable"}) from exc
    if not acquired:
        raise RateLimited(retry_after=20)

    pubsub = redis_client.pubsub(ignore_subscribe_messages=True)
    try:
        await pubsub.subscribe(f"mokama:notifications:stream:{channel_digest}")
    except Exception as exc:
        await pubsub.aclose()
        await redis_client.eval(
            _RELEASE_LEASE,
            1,
            lease_key,
            lease_token,
        )
        raise ServiceUnavailable(details={"reason": "stream_unavailable"}) from exc

    async def events() -> AsyncIterator[str]:
        position = starting_sequence
        try:
            while not await request.is_disconnected():
                try:
                    renewed = await redis_client.eval(
                        _RENEW_LEASE,
                        1,
                        lease_key,
                        lease_token,
                    )
                except Exception:
                    return
                if not renewed:
                    return
                try:
                    live = await _runtime(request).authenticate_access(access_token)
                except Exception:
                    return
                if live[0].id != user_id or live[1].id != principal[1].id:
                    return
                rows = await svc.stream_after(
                    user_id,
                    position,
                    limit=min(100, settings.pagination_max_limit),
                )
                if rows:
                    for row in rows:
                        # Revalidate before each private event, not merely once per
                        # database batch: revocation can race a long replay batch.
                        try:
                            live = await _runtime(request).authenticate_access(access_token)
                        except Exception:
                            return
                        if live[0].id != user_id or live[1].id != principal[1].id:
                            return
                        position = row.stream_seq
                        event_id = svc.cursor_codec.encode_stream(
                            sequence=position,
                            now=clock.now(),
                            caller=str(user_id),
                            filters=stream_filters,
                        )
                        payload = json.dumps(
                            NotificationService._public_item(row),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                        yield f"id: {event_id}\nevent: notification\ndata: {payload}\n\n"
                    # Wake-up hints have no data value; drain only a bounded number
                    # while PostgreSQL replay remains authoritative.
                    for _ in range(100):
                        if await pubsub.get_message(timeout=0.0) is None:
                            break
                    continue
                message = await pubsub.get_message(timeout=20.0)
                if message is None:
                    yield ": heartbeat\n\n"
                # Pub/Sub payloads are hints only; every loop re-reads PostgreSQL.
        except asyncio.CancelledError:
            raise
        except Exception:
            # The stream closes rather than emitting private diagnostic details.
            return
        finally:
            try:
                await pubsub.unsubscribe()
            finally:
                await pubsub.aclose()
                with contextlib.suppress(Exception):
                    await redis_client.eval(
                        _RELEASE_LEASE,
                        1,
                        lease_key,
                        lease_token,
                    )

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "X-Content-Type-Options": "nosniff",
        },
    )


__all__ = ["router"]
