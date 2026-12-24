"""Typed access to the ``settings`` table with a 60-second cache (Prompt 03, D4/D7).

Reading rules (documented for security and financial gating in DATA_IMPORT.md
and DECISIONS D-03-07):

* **Ordinary settings** are read from a per-process snapshot. The snapshot
  lives for :data:`SETTINGS_CACHE_TTL_SECONDS` of *monotonic* time, so a
  wall-clock change cannot extend or shorten it. Concurrent refreshes are
  coalesced: one database query serves every waiter.
* **Gating settings** (``SettingDef.gating``: money, security and OTP tunables)
  are read from the database on every call. A cached value is never used for
  them. They therefore never lag a committed change.
* **Invalidation.** A committed write publishes on Redis channel
  :data:`SETTINGS_INVALIDATION_CHANNEL`. Every process drops its snapshot. A
  rolled-back write never publishes. A missed message is bounded by the TTL.
  The listener reconnects with capped backoff and invalidates on reconnect,
  because messages sent while it was down are lost.
* **Failure behaviour.** A Redis outage does not freeze the cache: reads keep
  working and the TTL still bounds staleness. When fresh data is required and
  the database fails, the caller gets :class:`~app.core.errors.ServiceUnavailable`
  (HTTP 503). A stale snapshot is never served past its TTL.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any, Final, cast

import redis.asyncio as redis_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.async_diagnostics import emit_async_diagnostic
from app.core.errors import AppError, ServiceUnavailable
from app.core.logging import get_logger
from app.db.models.reference import Setting
from app.modules.reference.settings_registry import (
    BY_KEY,
    PUBLIC_KEYS,
    SettingDef,
    SettingValidationError,
    validate_value,
)

logger = get_logger(__name__)

#: One named TTL for the whole settings cache (D7). Not configurable per key.
SETTINGS_CACHE_TTL_SECONDS: Final[float] = 60.0
#: Redis pub/sub channel that wakes every process to drop its snapshot.
SETTINGS_INVALIDATION_CHANNEL: Final[str] = "mokama:settings:invalidate"
_INVALIDATION_MESSAGE: Final[str] = "invalidate"
_RECONNECT_MIN_SECONDS: Final[float] = 0.5
_RECONNECT_MAX_SECONDS: Final[float] = 30.0
SETTINGS_LISTENER_CLEANUP_TIMEOUT_SECONDS: Final[float] = 5.0


class SettingsConfigurationError(AppError):
    """A registered setting is missing, invalid or unknown in the database (500).

    This is an operator error, not a client error, so it is never shown in detail.
    """

    code = "SETTINGS_CONFIGURATION_ERROR"
    http_status = 500
    message_code = "error.internal"
    default_message = "An unexpected error occurred."


class SettingsService:
    """Process-wide settings reader. Create once in the lifespan and share it."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        monotonic: Callable[[], float] = time.monotonic,
        ttl_seconds: float = SETTINGS_CACHE_TTL_SECONDS,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._monotonic = monotonic
        self._ttl = ttl_seconds
        self._snapshot: dict[str, Any] | None = None
        self._expires_at = 0.0
        self._generation = 0
        self._refresh_lock = asyncio.Lock()
        self._listener_shutdown = asyncio.Event()
        #: Counters for tests and diagnostics; not used for control flow.
        self.db_loads = 0

    # ------------------------------------------------------------------ reads
    async def get(self, key: str) -> Any:
        """Return the validated, typed value of ``key``.

        Gating keys always hit the database. Every other key uses the snapshot.
        """
        definition = self._definition(key)
        if definition.gating:
            raw = await self._read_one(definition)
        else:
            raw = await self._cached_raw(definition)
        return self._typed(definition, raw)

    async def get_fresh(self, key: str) -> Any:
        """Return ``key`` straight from the database, bypassing the cache."""
        definition = self._definition(key)
        return self._typed(definition, await self._read_one(definition))

    async def public_config(self) -> dict[str, Any]:
        """The public allowlist as ``{KEY: value}``, sorted by key. Nothing else leaves here."""
        values: dict[str, Any] = {}
        for key in sorted(PUBLIC_KEYS):
            values[key] = await self.get(key)
        return values

    # ----------------------------------------------------------- invalidation
    def invalidate(self) -> None:
        """Drop the snapshot. Any refresh already in flight will not be stored."""
        self._snapshot = None
        self._expires_at = 0.0
        self._generation += 1

    def stop_invalidation_listener(self) -> None:
        """Request cooperative shutdown of this service's listener instance."""
        self._listener_shutdown.set()

    async def _wait_for_listener_retry(self, delay: float) -> None:
        """Wait for backoff or shutdown without leaving a helper task behind."""
        if self._listener_shutdown.is_set():
            return
        try:
            async with asyncio.timeout(delay):
                await self._listener_shutdown.wait()
        except TimeoutError:
            return

    async def run_invalidation_listener(self, redis_client: redis_asyncio.Redis) -> None:
        """Subscribe until shutdown is requested or the task is cancelled.

        Reconnects with capped exponential backoff. It invalidates after every
        (re)subscription, because any message sent while it was disconnected is lost.
        The shutdown event is instance-scoped; task cancellation remains supported
        for callers that use the historical task lifecycle directly.
        """
        backoff = _RECONNECT_MIN_SECONDS
        while not self._listener_shutdown.is_set():
            pubsub = None
            try:
                if self._listener_shutdown.is_set():
                    break
                emit_async_diagnostic("settings_listener", "before_pubsub_create")
                pubsub = redis_client.pubsub(ignore_subscribe_messages=True)
                emit_async_diagnostic("settings_listener", "pubsub_created")
                if self._listener_shutdown.is_set():
                    break
                emit_async_diagnostic("settings_listener", "before_subscribe")
                await pubsub.subscribe(SETTINGS_INVALIDATION_CHANNEL)
                emit_async_diagnostic("settings_listener", "subscribed")
                if self._listener_shutdown.is_set():
                    break
                self.invalidate()
                backoff = _RECONNECT_MIN_SECONDS
                emit_async_diagnostic("settings_listener", "before_listen")
                async for message in pubsub.listen():
                    # A Redis read may complete concurrently with cancellation.
                    # The event is authoritative even if the operation swallowed
                    # CancelledError and returned a final message.
                    if self._listener_shutdown.is_set():
                        break
                    if message is not None and message.get("type") == "message":
                        emit_async_diagnostic("settings_listener", "message_received")
                        self.invalidate()
                if self._listener_shutdown.is_set():
                    break
                raise ConnectionError("settings invalidation stream ended")
            except asyncio.CancelledError:
                emit_async_diagnostic("settings_listener", "cancelled")
                raise
            except Exception as exc:
                if self._listener_shutdown.is_set():
                    break
                cause = exc.__cause__ or exc.__context__
                cause_type = type(cause).__name__ if cause is not None else "none"
                emit_async_diagnostic(
                    "settings_listener",
                    f"connection_error_{type(exc).__name__}_cause_{cause_type}",
                )
                logger.warning(
                    "settings_invalidation_listener_retry",
                    error_type=type(exc).__name__,
                    cause_type=cause_type,
                    backoff_seconds=backoff,
                )
                # Avoid starting a new wait/reconnect after shutdown was requested.
                if self._listener_shutdown.is_set():
                    break
                await self._wait_for_listener_retry(backoff)
                backoff = min(backoff * 2, _RECONNECT_MAX_SECONDS)
            finally:
                if pubsub is not None:
                    emit_async_diagnostic("settings_listener", "before_pubsub_close")
                    try:
                        # redis-py 5.3.1 PubSub.aclose closes its owned connection;
                        # the client remains alive until lifespan has awaited us.
                        async with asyncio.timeout(SETTINGS_LISTENER_CLEANUP_TIMEOUT_SECONDS):
                            await cast(Any, pubsub).aclose()
                    except TimeoutError:
                        emit_async_diagnostic("settings_listener", "pubsub_close_timeout")
                        raise
                    emit_async_diagnostic("settings_listener", "pubsub_closed")
        emit_async_diagnostic("settings_listener", "shutdown_event_observed")

    # --------------------------------------------------------------- internals
    @staticmethod
    def _definition(key: str) -> SettingDef:
        definition = BY_KEY.get(key)
        if definition is None:
            raise SettingsConfigurationError(
                f"unknown setting {key!r}", details={"reason": "unregistered"}
            )
        if not definition.seeded:
            raise SettingsConfigurationError(
                f"setting {key!r} is derived and has no stored value",
                details={"reason": "derived"},
            )
        return definition

    async def _cached_raw(self, definition: SettingDef) -> Any:
        snapshot = await self._current_snapshot()
        if definition.key not in snapshot:
            raise SettingsConfigurationError(
                f"setting {definition.key!r} is missing from the database",
                details={"reason": "missing"},
            )
        return snapshot[definition.key]

    async def _current_snapshot(self) -> dict[str, Any]:
        if self._snapshot is not None and self._monotonic() < self._expires_at:
            return self._snapshot
        async with self._refresh_lock:
            # Another waiter may have refreshed while we queued: coalesce.
            if self._snapshot is not None and self._monotonic() < self._expires_at:
                return self._snapshot
            generation = self._generation
            loaded = await self._read_all()
            if generation == self._generation:
                self._snapshot = loaded
                self._expires_at = self._monotonic() + self._ttl
            return loaded

    async def _read_all(self) -> dict[str, Any]:
        try:
            async with self._sessionmaker() as session:
                rows = (await session.execute(select(Setting.key, Setting.value))).all()
        except Exception as exc:
            logger.error("settings_load_failed", error_type=type(exc).__name__)
            raise ServiceUnavailable(details={"reason": "settings_unavailable"}) from exc
        self.db_loads += 1
        return {row.key: row.value for row in rows}

    async def _read_one(self, definition: SettingDef) -> Any:
        try:
            async with self._sessionmaker() as session:
                row = (
                    await session.execute(
                        select(Setting.value).where(Setting.key == definition.key)
                    )
                ).first()
        except Exception as exc:
            logger.error("settings_load_failed", error_type=type(exc).__name__)
            raise ServiceUnavailable(details={"reason": "settings_unavailable"}) from exc
        self.db_loads += 1
        if row is None:
            raise SettingsConfigurationError(
                f"setting {definition.key!r} is missing from the database",
                details={"reason": "missing"},
            )
        return row.value

    @staticmethod
    def _typed(definition: SettingDef, raw: Any) -> Any:
        try:
            return validate_value(definition, raw)
        except SettingValidationError as exc:
            raise SettingsConfigurationError(
                f"stored value for {definition.key!r} is invalid: {exc}",
                details={"reason": "invalid"},
            ) from exc


async def publish_invalidation(redis_client: redis_asyncio.Redis) -> bool:
    """Tell every process to drop its snapshot. Call only after a successful commit.

    Best effort: returns ``False`` if Redis is unreachable. The TTL bounds the
    staleness in that case, so a failed publish must not fail the operator command.
    """
    try:
        await redis_client.publish(SETTINGS_INVALIDATION_CHANNEL, _INVALIDATION_MESSAGE)
    except Exception as exc:
        logger.warning("settings_publish_failed", error_type=type(exc).__name__)
        return False
    return True


__all__ = [
    "SETTINGS_CACHE_TTL_SECONDS",
    "SETTINGS_INVALIDATION_CHANNEL",
    "SETTINGS_LISTENER_CLEANUP_TIMEOUT_SECONDS",
    "SettingsConfigurationError",
    "SettingsService",
    "publish_invalidation",
]
