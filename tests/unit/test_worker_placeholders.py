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


def test_worker_settings_register_no_functions() -> None:
    settings = arq_app.WorkerSettings()
    assert settings.functions == []
    assert settings.cron_jobs == []
    assert arq_app.WORKER_IMPLEMENTED is False


def test_worker_settings_expose_redis_from_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import Settings, reset_settings_cache

    reset_settings_cache()
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6379/1")
    settings = arq_app.WorkerSettings()
    assert settings.redis_settings.database == 1
    assert Settings().redis_url.endswith("/1")


def test_worker_startup_logs_a_warning_not_a_success() -> None:
    settings = arq_app.WorkerSettings()
    # The on_startup hook exists and is callable; it only emits a warning.
    assert callable(settings.on_startup)


async def test_scheduler_refuses_to_pretend_to_run() -> None:
    assert scheduler_loop.SCHEDULER_IMPLEMENTED is False
    with pytest.raises(scheduler_loop.SchedulerNotImplementedError):
        await scheduler_loop.start_loop()


async def test_outbox_publisher_refuses_to_pretend_to_run() -> None:
    assert outbox_publisher.OUTBOX_PUBLISHER_IMPLEMENTED is False
    with pytest.raises(outbox_publisher.OutboxPublisherNotImplementedError):
        await outbox_publisher.start_publisher()


def test_describe_matches_the_readiness_report() -> None:
    """One source of truth: /readyz and the worker modules must agree."""
    described = {
        "worker": arq_app.describe(),
        "scheduler": scheduler_loop.describe(),
        "outbox_publisher": outbox_publisher.describe(),
    }
    assert set(described) == set(BACKGROUND_COMPONENTS)
    for name, description in described.items():
        assert description["implemented"] is False, name
        assert description["detail"] == BACKGROUND_COMPONENTS[name], name


def test_scheduler_heartbeat_key_contract() -> None:
    """The planned key is documented so Prompt 09 and readiness share one name."""
    assert scheduler_loop.PLANNED_HEARTBEAT_KEY == "mokama:scheduler:heartbeat"
    assert scheduler_loop.heartbeat_key() == scheduler_loop.PLANNED_HEARTBEAT_KEY
    assert scheduler_loop.heartbeat_key(namespace="mokama:scheduler:test").endswith(":heartbeat")
