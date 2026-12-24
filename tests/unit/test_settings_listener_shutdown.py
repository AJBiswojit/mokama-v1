"""Deterministic shutdown contract tests for the settings Pub/Sub listener."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any, cast

import pytest
from app.main import _stop_settings_listener
from app.modules.reference import settings_service as settings_service_module
from app.modules.reference.settings_service import SettingsService


class _ControlledPubSub:
    def __init__(self) -> None:
        self.subscribe_started = asyncio.Event()
        self.subscribe_release = asyncio.Event()
        self.listen_started = asyncio.Event()
        self.closed = False
        self.failure: Exception | None = None
        self.failure_event: asyncio.Event | None = None
        self.swallow_subscribe_cancel = False
        self.swallow_read_cancel = False

    async def subscribe(self, _channel: str) -> None:
        self.subscribe_started.set()
        if self.swallow_subscribe_cancel:
            try:
                await self.subscribe_release.wait()
            except asyncio.CancelledError:
                # Model a dependency operation completing while cancellation is
                # delivered; the listener must still observe its stop signal.
                return
        else:
            await self.subscribe_release.wait()

    def listen(self) -> AsyncIterator[dict[str, str]]:
        async def _messages() -> AsyncIterator[dict[str, str]]:
            self.listen_started.set()
            if self.failure is not None:
                if self.failure_event is not None:
                    self.failure_event.set()
                raise self.failure
            if self.swallow_read_cancel:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    # Model a read completing at the same time as cancellation.
                    yield {"type": "message", "data": "invalidate"}
                    return
            await asyncio.Event().wait()
            yield {}

        return _messages()

    async def aclose(self) -> None:
        self.closed = True


class _Redis:
    def __init__(self, *pubsubs: _ControlledPubSub) -> None:
        self.pubsubs = list(pubsubs)
        self.created = 0

    def pubsub(self, **_: Any) -> _ControlledPubSub:
        self.created += 1
        if self.pubsubs:
            return self.pubsubs.pop(0)
        raise AssertionError("listener unexpectedly reconnected")


def _service() -> SettingsService:
    return SettingsService(cast(Any, None))


def _listener(service: SettingsService, redis: _Redis) -> asyncio.Task[None]:
    return asyncio.create_task(
        service.run_invalidation_listener(cast(Any, redis)),
        name="settings-invalidation-listener",
    )


async def _stop_task(service: SettingsService, task: asyncio.Task[None]) -> None:
    service.stop_invalidation_listener()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_normal_shutdown_closes_pubsub_and_leaves_no_listener_task() -> None:
    service = _service()
    pubsub = _ControlledPubSub()
    pubsub.subscribe_release.set()
    redis = _Redis(pubsub)
    task = _listener(service, redis)
    await pubsub.listen_started.wait()

    await _stop_task(service, task)

    assert task.done()
    assert pubsub.closed
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "settings-invalidation-listener"]


async def test_shutdown_during_subscription_that_swallows_cancel_stops_before_listen() -> None:
    service = _service()
    pubsub = _ControlledPubSub()
    pubsub.swallow_subscribe_cancel = True
    task = _listener(service, _Redis(pubsub))
    await pubsub.subscribe_started.wait()

    await _stop_task(service, task)

    assert task.done()
    assert pubsub.closed
    assert not pubsub.listen_started.is_set()


async def test_shutdown_during_poll_that_completes_with_cancel_closes_pubsub() -> None:
    service = _service()
    pubsub = _ControlledPubSub()
    pubsub.subscribe_release.set()
    pubsub.swallow_read_cancel = True
    task = _listener(service, _Redis(pubsub))
    await pubsub.listen_started.wait()

    await _stop_task(service, task)

    assert task.done()
    assert pubsub.closed


async def test_shutdown_during_retry_backoff_wakes_listener_without_task_cancel() -> None:
    service = _service()
    pubsub = _ControlledPubSub()
    pubsub.subscribe_release.set()
    pubsub.failure = ConnectionError("connection reset")
    retry_started = asyncio.Event()
    original_wait: Callable[[float], Any] = service._wait_for_listener_retry

    async def observed_retry(delay: float) -> None:
        retry_started.set()
        await original_wait(delay)

    service._wait_for_listener_retry = observed_retry  # type: ignore[method-assign]
    task = _listener(service, _Redis(pubsub))
    await retry_started.wait()
    service.stop_invalidation_listener()
    await task

    assert task.done()
    assert pubsub.closed


async def test_connection_failure_immediately_before_shutdown_does_not_reconnect() -> None:
    service = _service()
    pubsub = _ControlledPubSub()
    pubsub.subscribe_release.set()
    failure_raised = asyncio.Event()

    pubsub.failure = ConnectionError("connection reset")
    pubsub.failure_event = failure_raised
    redis = _Redis(pubsub)
    task = _listener(service, redis)
    await failure_raised.wait()
    service.stop_invalidation_listener()
    await task

    assert redis.created == 1
    assert pubsub.closed


async def test_connection_failure_diagnostic_uses_safe_classification_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    pubsub = _ControlledPubSub()
    pubsub.subscribe_release.set()
    failure = RuntimeError("PRIVATE MESSAGE")
    failure.__cause__ = ConnectionError("PRIVATE CAUSE")
    pubsub.failure = failure
    diagnostic_seen = asyncio.Event()
    stages: list[str] = []

    def capture_diagnostic(
        _component: str, stage: str, *, task_snapshot: dict[str, Any] | None = None
    ) -> None:
        if stage.startswith("connection_error_"):
            stages.append(stage)
            diagnostic_seen.set()

    monkeypatch.setattr(settings_service_module, "emit_async_diagnostic", capture_diagnostic)
    task = _listener(service, _Redis(pubsub))
    await diagnostic_seen.wait()
    service.stop_invalidation_listener()
    await task

    assert stages == ["connection_error_RuntimeError_cause_ConnectionError"]
    assert all("PRIVATE" not in stage for stage in stages)
    assert pubsub.closed


async def test_shutdown_signal_wins_when_redis_operation_completion_races_cancel() -> None:
    service = _service()
    pubsub = _ControlledPubSub()
    pubsub.swallow_subscribe_cancel = True
    task = _listener(service, _Redis(pubsub))
    await pubsub.subscribe_started.wait()
    await _stop_task(service, task)

    assert pubsub.closed
    assert not pubsub.listen_started.is_set()


async def test_shutdown_budget_overrun_is_reported_after_task_termination() -> None:
    service = _service()
    listener_started = asyncio.Event()
    swallowed_first_cancel = asyncio.Event()
    release_after_second_cancel = asyncio.Event()

    async def delays_cancellation_once() -> None:
        listener_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            swallowed_first_cancel.set()
            try:
                await release_after_second_cancel.wait()
            except asyncio.CancelledError:
                raise

    task = asyncio.create_task(delays_cancellation_once())
    await listener_started.wait()
    over_budget, error = await _stop_settings_listener(service, task, timeout_seconds=0.01)

    assert swallowed_first_cancel.is_set()
    assert over_budget
    assert error is None
    assert task.done()
    assert task.cancelled()
    assert (
        len([pending for pending in asyncio.all_tasks() if pending is task and not pending.done()])
        == 0
    )


async def test_shutdown_event_is_terminal_for_its_service_instance() -> None:
    service = _service()
    pubsubs = [_ControlledPubSub(), _ControlledPubSub()]
    redis = _Redis(*pubsubs)
    # The shutdown signal is intentionally terminal for one service instance;
    # app restarts create a fresh SettingsService in each lifespan.
    for pubsub in pubsubs:
        pubsub.subscribe_release.set()
    task = _listener(service, redis)
    await pubsubs[0].listen_started.wait()
    await _stop_task(service, task)
    assert pubsubs[0].closed
    assert redis.created == 1


async def test_listener_restarts_cleanly_on_a_fresh_service_after_swallowed_cancel() -> None:
    first = _service()
    blocked_pubsub = _ControlledPubSub()
    blocked_pubsub.swallow_subscribe_cancel = True
    first_task = _listener(first, _Redis(blocked_pubsub))
    await blocked_pubsub.subscribe_started.wait()
    await _stop_task(first, first_task)
    assert blocked_pubsub.closed

    restarted = _service()
    healthy_pubsub = _ControlledPubSub()
    healthy_pubsub.subscribe_release.set()
    second_task = _listener(restarted, _Redis(healthy_pubsub))
    await healthy_pubsub.listen_started.wait()
    await _stop_task(restarted, second_task)
    assert healthy_pubsub.closed


async def test_shutdown_signals_are_independent_between_service_instances() -> None:
    first = _service()
    second = _service()
    first_pubsub = _ControlledPubSub()
    second_pubsub = _ControlledPubSub()
    first_pubsub.subscribe_release.set()
    second_pubsub.subscribe_release.set()
    first_task = _listener(first, _Redis(first_pubsub))
    second_task = _listener(second, _Redis(second_pubsub))
    await asyncio.gather(first_pubsub.listen_started.wait(), second_pubsub.listen_started.wait())

    first.stop_invalidation_listener()
    first_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_task
    assert not second_task.done()

    await _stop_task(second, second_task)
    assert first_pubsub.closed
    assert second_pubsub.closed
