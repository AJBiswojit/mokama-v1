"""Injectable time.

Part M8: "Use DB clock or injectable clock consistently in tests." Scattering
``datetime.now()`` through services makes business deadlines (a 24-hour
external-payment confirmation window, a 72-hour escalation, an idempotency
replay window) untestable and untimeable, so *every* time read that affects a
decision goes through a :class:`Clock`.

Three implementations:

* :class:`SystemClock` - production, UTC-only.
* :class:`FrozenClock` - tests, manually advanced; never sleeps.
* :class:`OffsetClock` - production wrapper that applies a measured skew.

All clocks return **timezone-aware UTC** datetimes. Naive datetimes are
rejected at the boundary rather than silently interpreted as local time, which
is how deadline bugs enter Indian-market products (Asia/Kolkata is +05:30, so a
naive value is wrong by a non-integer hour offset for part of the year).
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Protocol, runtime_checkable

UTC = dt.UTC


def utcnow() -> dt.datetime:
    """The only direct wall-clock read allowed outside this module.

    Services must not call ``datetime.now()``. ``utcnow`` exists so that
    :class:`SystemClock` and tests have one canonical implementation; the
    import guard test asserts exactly one module reads the clock.
    """
    return dt.datetime.now(UTC)


def ensure_aware(value: dt.datetime) -> dt.datetime:
    """Return ``value`` as an aware UTC datetime, rejecting naive input."""
    if value.tzinfo is None:
        raise ValueError("naive datetime rejected: business deadlines must be timezone-aware")
    return value.astimezone(UTC)


@runtime_checkable
class Clock(Protocol):
    """Read-only time source."""

    def now(self) -> dt.datetime:
        """Current time, always timezone-aware UTC."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Wait, in a way tests can skip."""
        ...


class SystemClock:
    """Wall clock in UTC. The production implementation."""

    __slots__ = ()

    def now(self) -> dt.datetime:
        return utcnow()

    async def sleep(self, seconds: float) -> None:
        if seconds > 0:
            await asyncio.sleep(seconds)

    def __repr__(self) -> str:
        return "SystemClock()"


class FrozenClock:
    """A clock that only moves when a test moves it.

    Mutable by design (Prompt 01 item 4): ``advance()`` and ``set()`` let a test
    step across a 24-hour boundary without waiting. ``sleep()`` advances the
    frozen time instead of blocking, so a service that "waits" for a retry does
    not slow the suite down.
    """

    __slots__ = ("_now",)

    def __init__(self, start: dt.datetime | None = None) -> None:
        self._now = (
            ensure_aware(start) if start is not None else dt.datetime(2026, 1, 1, tzinfo=UTC)
        )

    def now(self) -> dt.datetime:
        return self._now

    async def sleep(self, seconds: float) -> None:
        self.advance(seconds=seconds)

    def advance(
        self, *, seconds: float = 0, days: float = 0, microseconds: float = 0
    ) -> dt.datetime:
        """Move time forward and return the new instant."""
        self._now += dt.timedelta(seconds=seconds, days=days, microseconds=microseconds)
        return self._now

    def set(self, value: dt.datetime) -> dt.datetime:
        """Jump to an absolute instant (must be aware)."""
        self._now = ensure_aware(value)
        return self._now

    def __repr__(self) -> str:
        return f"FrozenClock({self._now.isoformat()})"


class OffsetClock:
    """Wrap a clock and apply a fixed offset.

    Used when a database clock is authoritative and the app clock is known to
    drift: the offset is measured once at start-up and applied consistently
    rather than recomputed per call.
    """

    __slots__ = ("_inner", "_offset")

    def __init__(self, inner: Clock, offset: dt.timedelta) -> None:
        self._inner = inner
        self._offset = offset

    def now(self) -> dt.datetime:
        return self._inner.now() + self._offset

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)
