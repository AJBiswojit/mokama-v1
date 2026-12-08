"""Scheduler loop placeholder (Prompt 09 owns the real engine).

Part A4 lists "timeout jobs were built but never started" as a defect of the old
system, and Part M8 requires distinguishing *process liveness*, *dependency
readiness* and *scheduler operational health*. The honest Prompt 00 position is:
the scheduler is not implemented, it writes no heartbeat, and ``/readyz`` must
say so rather than assume it is running.

This module therefore contains **no loop**. Adding a heartbeat here would be
indistinguishable from a working scheduler to an operator, which is exactly the
failure mode the pack warns about.
"""

from __future__ import annotations

from typing import Any, Final

#: Flipped to True by Prompt 09 when the deadline engine and its heartbeat exist.
SCHEDULER_IMPLEMENTED: Final[bool] = False

#: Planned poll interval from Part C1: the engine runs every 15-30 seconds.
PLANNED_TICK_SECONDS: Final[int] = 15

#: Redis key the future scheduler will write; documented (not written) so that
#: Prompt 09 and the readiness check use one agreed name.
PLANNED_HEARTBEAT_KEY: Final[str] = "mokama:scheduler:heartbeat"


def heartbeat_key(*, namespace: str | None = None) -> str:
    """Return the heartbeat key for a namespace (defaults to the shared key)."""
    return f"{namespace}:heartbeat" if namespace else PLANNED_HEARTBEAT_KEY


async def start_loop() -> None:
    """Refuse to start: there is no scheduler yet.

    Raising is deliberate. A no-op coroutine would let a supervisor believe the
    scheduler is running, violating Part M8's "no fake production success".
    """
    raise SchedulerNotImplementedError(
        "the MoKama scheduler is not implemented in Prompt 00; "
        "it is scheduled for Prompt 09 (deadline engine, leases, timer registry)"
    )


class SchedulerNotImplementedError(RuntimeError):
    """Raised by callers that try to run the not-yet-existing scheduler."""


def describe() -> dict[str, Any]:
    """Machine-readable description used by docs, tests and /readyz."""
    return {
        "implemented": SCHEDULER_IMPLEMENTED,
        "planned_tick_seconds": PLANNED_TICK_SECONDS,
        "planned_heartbeat_key": PLANNED_HEARTBEAT_KEY,
        "detail": "scheduler loop placeholder; no deadline engine exists (Prompt 09)",
    }
