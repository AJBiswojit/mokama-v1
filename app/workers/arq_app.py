"""ARQ notification worker using the existing database and Redis infrastructure."""

from __future__ import annotations

from typing import Any, ClassVar, Final

from arq import cron
from arq.connections import RedisSettings
from arq.typing import WorkerCoroutine

from app.core.clock import SystemClock
from app.core.config import Settings, get_settings
from app.core.db import create_engine, create_sessionmaker
from app.core.logging import get_logger
from app.modules.notifications.delivery import DeliveryWorker
from app.modules.reference.settings_service import SettingsService
from app.modules.scheduler.handlers import production_registry
from app.workers.outbox_publisher import OutboxPublisher
from app.workers.scheduler_loop import SchedulerEngine

WORKER_IMPLEMENTED: Final[bool] = True
DEFAULT_QUEUE_NAME = "arq:queue:mokama"
_POLL_SECONDS = frozenset(range(0, 60, 5))
#: Binding Part E11 cadence for the deadline-engine tick.
_TICK_SECONDS = frozenset(range(0, 60, 15))
logger = get_logger(__name__)


async def poll_notification_work(ctx: dict[str, Any]) -> dict[str, Any]:
    """Poll durable outbox events and then eligible external delivery intents."""
    outbox: OutboxPublisher = ctx["notification_outbox_publisher"]
    deliveries: DeliveryWorker = ctx["notification_delivery_worker"]
    outbox_result = await outbox.run_once()
    delivery_result = await deliveries.run_once()
    return {"outbox": outbox_result, "deliveries": delivery_result}


async def run_scheduler_tick(ctx: dict[str, Any]) -> dict[str, Any]:
    """One deadline-engine tick: recover, materialize, claim, execute, beat."""
    engine: SchedulerEngine = ctx["scheduler_engine"]
    return await engine.tick()


class WorkerSettings:
    """ARQ entry point with a five-second durable notification poll cadence."""

    functions: ClassVar[list[WorkerCoroutine]] = [poll_notification_work, run_scheduler_tick]
    cron_jobs: ClassVar[list[Any]] = [
        cron(poll_notification_work, second=set(_POLL_SECONDS), run_at_startup=True),
        cron(run_scheduler_tick, second=set(_TICK_SECONDS), run_at_startup=True),
    ]
    queue_name: ClassVar[str] = DEFAULT_QUEUE_NAME
    max_jobs: ClassVar[int] = 4
    job_timeout: ClassVar[int] = 300
    keep_result: ClassVar[int] = 60
    health_check_interval: ClassVar[int] = 30

    def __init__(self) -> None:
        settings = get_settings()
        self.redis_settings = RedisSettings.from_dsn(settings.redis_url)
        self.on_startup = self._on_startup
        self.on_shutdown = self._on_shutdown

    async def _on_startup(self, ctx: dict[str, Any]) -> None:
        settings: Settings = get_settings()
        engine = create_engine(settings)
        sessions = create_sessionmaker(engine)
        settings_service = SettingsService(sessions)
        ctx["settings"] = settings
        ctx["clock"] = SystemClock()
        ctx["sessionmaker"] = sessions
        ctx["settings_service"] = settings_service
        ctx["engine"] = engine
        ctx["notification_outbox_publisher"] = OutboxPublisher(
            sessions, settings, ctx["clock"], ctx["redis"], settings_service=settings_service
        )
        # No production adapters are registered until actual provider contracts
        # are approved. DeliveryWorker fails closed for all external channels.
        ctx["notification_delivery_worker"] = DeliveryWorker(
            sessions,
            settings,
            ctx["clock"],
            ctx["redis"],
            settings_service,
            adapters={},
        )
        ctx["scheduler_engine"] = SchedulerEngine(
            sessions,
            settings,
            ctx["clock"],
            ctx["redis"],
            production_registry(),
            settings_reader=settings_service,
        )
        logger.info("notification_worker_started", queue_name=self.queue_name)

    async def _on_shutdown(self, ctx: dict[str, Any]) -> None:
        scheduler: SchedulerEngine | None = ctx.get("scheduler_engine")
        if scheduler is not None:
            scheduler.request_stop()
        engine = ctx.get("engine")
        if engine is not None:
            await engine.dispose()
        logger.info("notification_worker_stopped")


def describe() -> dict[str, Any]:
    return {
        "implemented": WORKER_IMPLEMENTED,
        "detail": "Prompt 07 ARQ notification worker exists; API has no worker heartbeat",
        "queue_name": DEFAULT_QUEUE_NAME,
        "functions": [poll_notification_work.__name__, run_scheduler_tick.__name__],
        "cron_poll_seconds": sorted(_POLL_SECONDS),
        "scheduler_tick_seconds": sorted(_TICK_SECONDS),
        "external_providers_configured": False,
    }
