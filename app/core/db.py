"""PostgreSQL engine and connectivity probe.

Prompt 00 responsibility: one async engine per process with bounded timeouts.
The UnitOfWork, ``SELECT ... FOR UPDATE`` helpers, session dependency and
statement/lock timeout policy are Prompt 01 (Part C3). No table is defined in
Prompt 00 - the schema starts in Prompt 02 - so the probe below queries
``pg_catalog`` only.
"""

from __future__ import annotations

import asyncio
import enum
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.core.config import Settings

#: Extensions the schema depends on (Part C2 / Part M2, created in Prompt 02).
REQUIRED_EXTENSIONS: tuple[str, ...] = ("pgcrypto", "btree_gist", "pg_trgm", "citext")


class DependencyStatus(enum.StrEnum):
    OK = "ok"
    UNAVAILABLE = "unavailable"
    NOT_CONFIGURED = "not_configured"


@dataclass(frozen=True, slots=True)
class DependencyCheck:
    """Result of probing one hard dependency."""

    name: str
    status: DependencyStatus
    detail: str = ""
    latency_ms: float | None = None

    @property
    def ok(self) -> bool:
        return self.status is DependencyStatus.OK


def create_engine(settings: Settings) -> AsyncEngine:
    """Create the application engine.

    ``connect_args`` are asyncpg-specific and bounded so a hung network path can
    never make ``/readyz`` hang: readiness must answer within its own timeout.
    """
    return create_async_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=0,
        pool_timeout=settings.db_pool_timeout_seconds,
        pool_pre_ping=True,
        echo=False,
        connect_args={"timeout": settings.db_connect_timeout_seconds},
    )


def create_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[object]:
    """Session factory used by Prompt 01's UnitOfWork."""
    return async_sessionmaker(engine, expire_on_commit=False)


async def check_database(engine: AsyncEngine, settings: Settings) -> DependencyCheck:
    """Verify real connectivity, the server major version and the extensions.

    Returns ``UNAVAILABLE`` with a short reason instead of raising, so the
    readiness endpoint can report *all* dependencies in one response.
    """
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:

        async def _probe() -> str:
            async with engine.connect() as connection:
                version_num = (
                    await connection.execute(text("SHOW server_version_num"))
                ).scalar_one()
                extensions = set(
                    (
                        await connection.execute(
                            text(
                                "SELECT extname FROM pg_extension "
                                "WHERE extname = ANY(:names)"
                            ),
                            {"names": list(REQUIRED_EXTENSIONS)},
                        )
                    ).scalars()
                )
            major = int(str(version_num)) // 10000
            if major != 16:
                raise RuntimeError(f"expected PostgreSQL 16, got server_version_num={version_num}")
            missing = sorted(set(REQUIRED_EXTENSIONS) - extensions)
            if missing:
                raise RuntimeError(f"missing required extensions: {', '.join(missing)}")
            return f"PostgreSQL {major} reachable, {len(REQUIRED_EXTENSIONS)} extensions present"

        detail = await asyncio.wait_for(_probe(), timeout=settings.db_readiness_timeout_seconds)
    except TimeoutError:
        return DependencyCheck(
            name="database",
            status=DependencyStatus.UNAVAILABLE,
            detail=f"timed out after {settings.db_readiness_timeout_seconds}s",
        )
    except Exception as exc:  # noqa: BLE001 - reported, never raised, to the caller
        return DependencyCheck(
            name="database",
            status=DependencyStatus.UNAVAILABLE,
            detail=_short_error(exc),
        )
    return DependencyCheck(
        name="database",
        status=DependencyStatus.OK,
        detail=detail,
        latency_ms=round((loop.time() - started) * 1000, 2),
    )


def _short_error(exc: BaseException) -> str:
    """One-line, credential-free description suitable for an HTTP body."""
    message = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    return message[:300]
