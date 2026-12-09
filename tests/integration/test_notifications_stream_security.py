"""SSE replay, authority revalidation, leases and pool-lifetime regressions."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as redis_asyncio
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.errors import RateLimited, ServiceUnavailable, Unauthorized
from app.core.pagination import CursorCodec
from app.core.security import hmac_sha256
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession, User
from app.db.models.trust_ops import Notification
from app.modules.notifications import router as notification_router
from app.modules.notifications.service import NotificationService
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from starlette.requests import Request

pytestmark = pytest.mark.integration


class LiveAuth:
    def __init__(self, user: User, session: AuthSession, *, fail_on: int | None = None) -> None:
        self.user = user
        self.session = session
        self.calls = 0
        self.fail_on = fail_on

    async def authenticate_access(self, token: str) -> tuple[User, AuthSession, list[Any]]:
        assert token == "stream-test-token"
        self.calls += 1
        if self.fail_on == self.calls:
            raise Unauthorized()
        return self.user, self.session, []


def _make_request(
    app: FastAPI,
    *,
    user: User,
    session: AuthSession,
    disconnected: list[bool],
    last_event_id: str | None = None,
) -> Request:
    headers = [(b"authorization", b"Bearer stream-test-token")]
    if last_event_id is not None:
        headers.append((b"last-event-id", last_event_id.encode()))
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
            "headers": headers,
            "client": ("test", 12345),
            "server": ("test", 80),
            "app": app,
            "router": app.router,
        }
    )
    request.is_disconnected = AsyncMock(side_effect=disconnected)  # type: ignore[method-assign]
    return request


def _app(settings: Settings, clock: FrozenClock, sessions: Any, redis_client: Any) -> FastAPI:
    app = FastAPI()
    app.state.settings = settings
    app.state.clock = clock
    app.state.sessionmaker = sessions
    app.state.redis = redis_client
    app.state.notification_service = NotificationService(sessions, settings, clock)
    return app


def _item(user_id: uuid.UUID, sequence: int) -> Notification:
    return Notification(
        user_id=user_id,
        notification_type="request_received",
        title_code="notification.request_received.title",
        body_code="notification.request_received.body",
        params={},
        dedupe_key=f"sse:{user_id}:{sequence}",
        language="en",
        template_version=1,
        rendered_title=f"Private event {sequence}",
        rendered_body=f"Private body {sequence}",
        stream_seq=sequence,
    )


async def _seed_stream_rows(
    sessions: Any, user_id: uuid.UUID, count: int
) -> tuple[User, AuthSession]:
    user = User(
        id=user_id,
        phone_e164=f"+916{user_id.int % 10**9:09d}",
        status="active",
        notification_stream_seq=count,
    )
    session = AuthSession(id=uuid.uuid4(), user_id=user_id)
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(user)
        uow.session.raw.add_all([_item(user_id, seq) for seq in range(1, count + 1)])
    return user, session


def _cursor(settings: Settings, clock: FrozenClock, user_id: uuid.UUID, sequence: int) -> str:
    return CursorCodec(
        settings.app_secret.get_secret_value(),
        ttl_seconds=settings.pagination_cursor_ttl_seconds,
    ).encode_stream(
        sequence=sequence,
        now=clock.now(),
        caller=str(user_id),
        filters={"purpose": "notification-stream"},
    )


def _lease_key(settings: Settings, user_id: uuid.UUID) -> str:
    return "mokama:notifications:stream-lease:" + hmac_sha256(
        settings.app_secret.get_secret_value(), f"notification-stream:{user_id}"
    )


def _iterator(response: StreamingResponse) -> AsyncGenerator[str, None]:
    return cast(AsyncGenerator[str, None], response.body_iterator)


def _event_payload(chunk: str) -> tuple[str, str]:
    lines = dict(line.split(": ", 1) for line in chunk.strip().splitlines() if ": " in line)
    return lines["id"], lines["data"]


async def test_last_event_id_replays_on_second_instance_and_releases_lease(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    user, auth_session = await _seed_stream_rows(sessionmaker, user_id, 1)
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    first_app = _app(test_settings, frozen_clock, sessionmaker, redis_client)
    second_app = _app(test_settings, frozen_clock, sessionmaker, redis_client)
    runtime = LiveAuth(user, auth_session)
    monkeypatch.setattr(notification_router, "_runtime", lambda _request: runtime)
    try:
        first_request = _make_request(
            first_app,
            user=user,
            session=auth_session,
            disconnected=[False, True],
            last_event_id=_cursor(test_settings, frozen_clock, user_id, 0),
        )
        first_response = await notification_router.stream_notifications(
            first_request,
            (user, auth_session, []),
            _cursor(test_settings, frozen_clock, user_id, 0),
        )
        first_chunks = [chunk async for chunk in _iterator(first_response)]
        first_id, first_payload = _event_payload(first_chunks[0])
        assert "Private event 1" in first_payload
        assert await redis_client.get(_lease_key(test_settings, user_id)) is None

        async with UnitOfWork(sessionmaker) as uow:
            user_row = await uow.session.raw.get(User, user_id)
            assert user_row is not None
            user_row.notification_stream_seq = 2
            uow.session.raw.add(_item(user_id, 2))
        second_request = _make_request(
            second_app,
            user=user,
            session=auth_session,
            disconnected=[False, True],
            last_event_id=first_id,
        )
        second_response = await notification_router.stream_notifications(
            second_request, (user, auth_session, []), first_id
        )
        replay = [chunk async for chunk in _iterator(second_response)]
        assert len(replay) == 1 and "Private event 2" in replay[0]
        assert b"Private event 1" not in replay[0].encode()
    finally:
        await redis_client.aclose()


async def test_session_revocation_stops_private_emission_within_a_replay_batch(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    user, session = await _seed_stream_rows(sessionmaker, user_id, 2)
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    app = _app(test_settings, frozen_clock, sessionmaker, redis_client)
    runtime = LiveAuth(user, session, fail_on=3)
    monkeypatch.setattr(notification_router, "_runtime", lambda _request: runtime)
    cursor = _cursor(test_settings, frozen_clock, user_id, 0)
    request = _make_request(
        app, user=user, session=session, disconnected=[False, False, True], last_event_id=cursor
    )
    response = await notification_router.stream_notifications(request, (user, session, []), cursor)
    try:
        iterator = _iterator(response)
        first = await anext(iterator)
        assert "Private event 1" in first
        # The next fetch revalidates before emission; it must not disclose event 2.
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)
    finally:
        await _iterator(response).aclose()
        assert await redis_client.get(_lease_key(test_settings, user_id)) is None
        await redis_client.aclose()


async def test_two_live_connections_are_limited_across_app_instances(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    user, session = await _seed_stream_rows(sessionmaker, user_id, 1)
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    first_app = _app(test_settings, frozen_clock, sessionmaker, redis_client)
    other_app = _app(test_settings, frozen_clock, sessionmaker, redis_client)
    runtime = LiveAuth(user, session)
    monkeypatch.setattr(notification_router, "_runtime", lambda _request: runtime)
    first = await notification_router.stream_notifications(
        _make_request(
            first_app,
            user=user,
            session=session,
            disconnected=[False, False],
            last_event_id=_cursor(test_settings, frozen_clock, user_id, 0),
        ),
        (user, session, []),
        _cursor(test_settings, frozen_clock, user_id, 0),
    )
    try:
        assert "Private event" in await anext(_iterator(first))
        with pytest.raises(RateLimited):
            await notification_router.stream_notifications(
                _make_request(other_app, user=user, session=session, disconnected=[False]),
                (user, session, []),
                None,
            )
    finally:
        await _iterator(first).aclose()
        assert await redis_client.get(_lease_key(test_settings, user_id)) is None
        await redis_client.aclose()


async def test_idle_stream_holds_no_database_connection_and_cancellation_releases_lease(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    user, session = await _seed_stream_rows(sessionmaker, user_id, 0)
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    app = _app(test_settings, frozen_clock, sessionmaker, redis_client)
    runtime = LiveAuth(user, session)
    monkeypatch.setattr(notification_router, "_runtime", lambda _request: runtime)
    pubsub = None
    original_pubsub = redis_client.pubsub

    def capture_pubsub(*args: Any, **kwargs: Any) -> Any:
        nonlocal pubsub
        pubsub = original_pubsub(*args, **kwargs)
        return pubsub

    monkeypatch.setattr(redis_client, "pubsub", capture_pubsub)
    cursor = _cursor(test_settings, frozen_clock, user_id, 0)
    request = _make_request(
        app, user=user, session=session, disconnected=[False, False], last_event_id=cursor
    )
    response = await notification_router.stream_notifications(request, (user, session, []), cursor)
    assert pubsub is not None
    monkeypatch.setattr(pubsub, "get_message", AsyncMock(return_value=None))
    try:
        heartbeat = await anext(_iterator(response))
        assert heartbeat == ": heartbeat\n\n"
        bind = sessionmaker.kw["bind"]
        assert bind.pool.checkedout() == 0
    finally:
        await _iterator(response).aclose()
        assert await redis_client.get(_lease_key(test_settings, user_id)) is None
        await redis_client.aclose()


async def test_database_stream_authentication_failure_emits_no_private_payload(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    test_redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    user, session = await _seed_stream_rows(sessionmaker, user_id, 1)
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    app = _app(test_settings, frozen_clock, sessionmaker, redis_client)
    runtime = LiveAuth(user, session)
    monkeypatch.setattr(notification_router, "_runtime", lambda _request: runtime)
    service = app.state.notification_service

    async def db_auth_failure(*args: Any, **kwargs: Any) -> list[Notification]:
        raise ServiceUnavailable()

    monkeypatch.setattr(service, "stream_after", db_auth_failure)
    cursor = _cursor(test_settings, frozen_clock, user_id, 0)
    request = _make_request(
        app, user=user, session=session, disconnected=[False, True], last_event_id=cursor
    )
    response = await notification_router.stream_notifications(request, (user, session, []), cursor)
    try:
        with pytest.raises(StopAsyncIteration):
            await anext(_iterator(response))
    finally:
        await _iterator(response).aclose()
        assert await redis_client.get(_lease_key(test_settings, user_id)) is None
        await redis_client.aclose()


async def test_redis_outage_fails_stream_closed_without_leaking_payload(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    user_id = uuid.uuid4()
    user, session = await _seed_stream_rows(sessionmaker, user_id, 1)
    app = _app(
        test_settings,
        frozen_clock,
        sessionmaker,
        redis_asyncio.Redis.from_url("redis://127.0.0.1:1/1", socket_connect_timeout=0.05),
    )
    runtime = LiveAuth(user, session)
    monkeypatch.setattr(notification_router, "_runtime", lambda _request: runtime)
    try:
        with pytest.raises(ServiceUnavailable):
            await notification_router.stream_notifications(
                _make_request(app, user=user, session=session, disconnected=[False]),
                (user, session, []),
                None,
            )
    finally:
        await app.state.redis.aclose()
