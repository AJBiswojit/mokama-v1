"""Background workers must never claim capability they do not have.

Owner brief STEP 4 item 3: "Scheduler and worker placeholders must be explicitly
reported as not implemented or not configured. Do not fabricate worker health or
background processing capabilities."

Prompt 09 shipped the real scheduler engine, so the scheduler is now honestly
reported as implemented with its typed handler registry; the worker and outbox
publisher remain without a heartbeat contract and stay out of the readiness
decision. These tests pin the honesty contract in both states.
"""

from __future__ import annotations

import pytest
from app.api.health import BACKGROUND_COMPONENTS
from app.workers import arq_app, outbox_publisher, scheduler_loop

pytestmark = pytest.mark.unit


def test_worker_settings_register_notification_polling_and_scheduler_tick() -> None:
    settings = arq_app.WorkerSettings()
    assert settings.functions == [arq_app.poll_notification_work, arq_app.run_scheduler_tick]
    assert len(settings.cron_jobs) == 2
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


def test_scheduler_is_implemented_with_a_typed_registry() -> None:
    assert scheduler_loop.SCHEDULER_IMPLEMENTED is True
    described = scheduler_loop.describe()
    assert described["implemented"] is True
    assert described["tick_seconds"] == 15
    assert described["heartbeat_key"] == "mokama:scheduler:heartbeat"
    handlers = described["handlers"]
    assert "HONOUR_VERIFY" in handlers
    assert handlers["HONOUR_VERIFY"] == "self_managed"
    # Prompt 12 implemented REQUEST_EXPIRE; Prompt 14 owns the canonical
    # funding timers. The legacy BOOKING_EXPIRE remains manifest-only.
    assert handlers["REQUEST_EXPIRE"] == "transactional"
    assert handlers["FUNDING_WINDOW_EXPIRE"] == "transactional"
    assert handlers["FUNDING_REMINDER"] == "transactional"
    assert "BOOKING_EXPIRE" not in handlers


def test_outbox_publisher_is_registered_as_implemented() -> None:
    assert outbox_publisher.OUTBOX_PUBLISHER_IMPLEMENTED is True
    assert callable(outbox_publisher.start_publisher)
    assert outbox_publisher.describe()["durable_source"] == "outbox_events"


def test_describe_matches_the_readiness_report() -> None:
    """One source of truth: /readyz and the worker modules must agree."""
    described = {
        "worker": arq_app.describe(),
        "outbox_publisher": outbox_publisher.describe(),
    }
    assert set(BACKGROUND_COMPONENTS) == set(described)
    assert described["worker"]["implemented"] is True
    assert described["outbox_publisher"]["implemented"] is True
    for name in described:
        assert BACKGROUND_COMPONENTS[name] == described[name]["detail"]


def test_scheduler_heartbeat_key_contract() -> None:
    """The documented key is shared by the engine and the readiness check."""
    assert scheduler_loop.PLANNED_HEARTBEAT_KEY == "mokama:scheduler:heartbeat"
    assert scheduler_loop.heartbeat_key() == scheduler_loop.PLANNED_HEARTBEAT_KEY
    assert scheduler_loop.heartbeat_key(namespace="mokama:scheduler:test").endswith(":heartbeat")
