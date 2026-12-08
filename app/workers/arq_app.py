"""ARQ worker placeholder.

PROMPT 00 item 5 forbids business logic, and Part M8 forbids "a handler
registered as a fake production success". So this module exposes the ARQ
``WorkerSettings`` shape - which is what future prompts extend - but registers
**no** functions and does **not** claim health.

Why a real ``WorkerSettings`` object is safe to define: ARQ only runs functions
listed in ``functions``. With an empty tuple the worker starts, logs a warning
and idles; it cannot silently pretend to process jobs.

Enabling the worker in a deployment before a queue consumer exists would be a
false capability claim, so this module sets :data:`WORKER_IMPLEMENTED` to
``False`` and ``/readyz`` reports the worker as ``not_implemented``.
"""

from __future__ import annotations

from typing import Any, ClassVar, Final

from app.core.config import Settings, get_settings

#: Flipped to True by the prompt that ships the first real job consumer.
WORKER_IMPLEMENTED: Final[bool] = False

#: Queue name used by future job registration. Stable so deployments can be
#: prepared, but nothing enqueues or consumes yet.
DEFAULT_QUEUE_NAME = "arq:queue:mokama"


class WorkerSettings:
    """ARQ entry point (``arq app.workers.arq_app.WorkerSettings``).

    Intentionally minimal: no functions, no cron jobs, no fabricated successes.
    """

    functions: ClassVar[list[Any]] = []
    cron_jobs: ClassVar[list[Any]] = []
    queue_name: ClassVar[str] = DEFAULT_QUEUE_NAME
    max_jobs: ClassVar[int] = 10
    job_timeout: ClassVar[int] = 300
    keep_result: ClassVar[int] = 3600
    health_check_interval: ClassVar[int] = 30

    def __init__(self) -> None:
        settings: Settings = get_settings()
        # ARQ requires a ``redis_settings`` object; building it here proves the
        # configuration variable wiring without opening a connection.
        from arq.connections import RedisSettings

        self.redis_settings = RedisSettings.from_dsn(settings.redis_url)
        self.on_startup = self._on_startup

    async def _on_startup(self, ctx: dict[str, Any]) -> None:
        from app.core.logging import get_logger

        get_logger(__name__).warning(
            "arq_worker_started_without_job_consumers",
            implemented=WORKER_IMPLEMENTED,
            queue_name=self.queue_name,
        )


def describe() -> dict[str, Any]:
    """Machine-readable description used by docs, tests and /readyz."""
    return {
        "implemented": WORKER_IMPLEMENTED,
        "queue_name": DEFAULT_QUEUE_NAME,
        "functions": [],
        "detail": "ARQ worker placeholder; no job queue consumer is started",
    }
