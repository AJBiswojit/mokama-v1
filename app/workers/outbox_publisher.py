"""Outbox publisher placeholder.

Part C3: domain events are written to ``outbox_events`` in the same transaction
as the state change, and a publisher delivers them afterwards - so no external
call ever happens inside an open transaction (Part B rule 8).

Neither the table (Prompt 02) nor any producer (Prompt 07+) exists in Prompt 00.
This module records the contract and refuses to run rather than looping over
nothing and reporting success.
"""

from __future__ import annotations

from typing import Any, Final

OUTBOX_PUBLISHER_IMPLEMENTED: Final[bool] = False

#: Planned poll interval; the publisher claims rows with FOR UPDATE SKIP LOCKED.
PLANNED_POLL_SECONDS: Final[int] = 5


class OutboxPublisherNotImplementedError(RuntimeError):
    """Raised by callers that try to run the not-yet-existing publisher."""


async def start_publisher() -> None:
    """Refuse to start: there is no outbox table or producer yet."""
    raise OutboxPublisherNotImplementedError(
        "the outbox publisher is not implemented in Prompt 00; "
        "it depends on outbox_events (Prompt 02) and its first producers"
    )


def describe() -> dict[str, Any]:
    """Machine-readable description used by docs, tests and /readyz."""
    return {
        "implemented": OUTBOX_PUBLISHER_IMPLEMENTED,
        "planned_poll_seconds": PLANNED_POLL_SECONDS,
        "detail": "outbox publisher placeholder; no outbox table exists (Prompt 01+)",
    }
