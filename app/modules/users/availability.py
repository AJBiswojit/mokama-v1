"""The approved worker-availability contract (shared single source of truth).

Owner decision 8 of the ten approved V3 policies: availability expires 24 hours
after ``available_updated_at`` unless refreshed. Prompt 11 U-2 consolidates
every reader onto this one contract and freezes the shared
``AVAILABILITY_TTL_SECONDS`` registry key at exactly 86400 seconds, so runtime
configuration can never silently extend or shorten the approved window.

Read-time effective availability is authoritative: a stale Boolean flag with an
expired anchor is *not* current availability, and a delayed or unavailable
scheduler never extends it. Discovery reads, ranking, match blasts and interest
operations never refresh the anchor — only the explicit authorized
``POST /me/worker-profile/availability`` update establishes a new generation.
"""

from __future__ import annotations

import datetime as dt
from typing import Final

#: The approved fixed availability TTL (seconds). The ``AVAILABILITY_TTL_SECONDS``
#: settings key is frozen to this value; both must agree (asserted in tests).
AVAILABILITY_TTL_SECONDS: Final[int] = 86400

#: The canonical scheduler action type that expires one availability
#: generation (Part M8 registry, owner Prompt 11).
AVAILABILITY_EXPIRE: Final[str] = "AVAILABILITY_EXPIRE"


def effective_available(
    *, is_available: bool, available_updated_at: dt.datetime | None, now: dt.datetime
) -> bool:
    """``is_available AND available_updated_at + 86400s > now``.

    A missing anchor is never available. At the exact expiry boundary
    (``anchor + TTL == now``) the worker is unavailable.
    """
    if not is_available or available_updated_at is None:
        return False
    return available_updated_at + dt.timedelta(seconds=AVAILABILITY_TTL_SECONDS) > now


def availability_deadline(available_updated_at: dt.datetime) -> dt.datetime:
    """The exact expiry instant of one availability generation."""
    return available_updated_at + dt.timedelta(seconds=AVAILABILITY_TTL_SECONDS)


__all__ = [
    "AVAILABILITY_EXPIRE",
    "AVAILABILITY_TTL_SECONDS",
    "availability_deadline",
    "effective_available",
]
