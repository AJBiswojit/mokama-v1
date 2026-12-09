"""Placeholder workers must never claim capability they do not have.

Owner brief STEP 4 item 3: "Scheduler and worker placeholders must be explicitly
reported as not implemented or not configured. Do not fabricate worker health or
background processing capabilities."

These tests pin the honesty contract so a later prompt cannot quietly flip a
placeholder into an apparent success.
"""

from __future__ import annotations

import pytest
from app.api.health import BACKGROUND_COMPONENTS
from app.workers import arq_app, outbox_publisher, scheduler_loop

pytestmark = pytest.mark.unit


def test_worker_settings_register_notification_polling() -> None:
    settings = arq_app.WorkerSettings()
    assert settings.functions == [arq_app.poll_notification_work]
    assert len(settings.cron_jobs) == 1
    assert arq_app.WORKER_IMPLEMENTED is True


def test_worker_settings_expose_redis_from_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import Settings, reset_settings_cache

    reset_settings_cache()
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6379/1")
    settings = arq_app.WorkerSettings()
    assert settings.redis_settings.database == 1
    assert Settings().redis_url.endswith("/1")


def test_worker_lifecycle_hooks_are_registered() -> None:
    settings = arq_app.WorkerSettings()
    assert callable(settings.on_startup)
    assert callable(settings.on_shutdown)


async def test_scheduler_refuses_to_pretend_to_run() -> None:
    assert scheduler_loop.SCHEDULER_IMPLEMENTED is False
    with pytest.raises(scheduler_loop.SchedulerNotImplementedError):
        await scheduler_loop.start_loop()


def test_outbox_publisher_is_registered_as_implemented() -> None:
    assert outbox_publisher.OUTBOX_PUBLISHER_IMPLEMENTED is True
    assert callable(outbox_publisher.start_publisher)
    assert outbox_publisher.describe()["durable_source"] == "outbox_events"


def test_describe_matches_the_readiness_report() -> None:
    """One source of truth: /readyz and the worker modules must agree."""
    described = {
        "worker": arq_app.describe(),
        "scheduler": scheduler_loop.describe(),
        "outbox_publisher": outbox_publisher.describe(),
    }
    assert set(described) == set(BACKGROUND_COMPONENTS)
    assert described["worker"]["implemented"] is True
    assert described["outbox_publisher"]["implemented"] is True
    assert described["scheduler"]["implemented"] is False
    for name in described:
        assert BACKGROUND_COMPONENTS[name] == described[name]["detail"]


def test_scheduler_heartbeat_key_contract() -> None:
    """The planned key is documented so Prompt 09 and readiness share one name."""
    assert scheduler_loop.PLANNED_HEARTBEAT_KEY == "mokama:scheduler:heartbeat"
    assert scheduler_loop.heartbeat_key() == scheduler_loop.PLANNED_HEARTBEAT_KEY
    assert scheduler_loop.heartbeat_key(namespace="mokama:scheduler:test").endswith(":heartbeat")
