"""Shared machinery for the operator commands (seed and import).

Operator commands run outside the request path, on the migration or seed
connection, never on the runtime role (D8). They share three rules:

* one transaction per run, under a transaction-scoped advisory lock, so two
  operators cannot interleave writes;
* writes happen only after the whole run has been planned and validated;
* counts are reported per entity so a rerun can be shown to change nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings
from app.core.uow import TransactionSession

#: Transaction-scoped advisory lock key shared by every reference-data writer.
REFERENCE_LOCK_KEY: Final[int] = 7_403_001


class OperatorRejectedError(Exception):
    """The run was refused. Nothing was written. The message lists every problem."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = list(problems)
        super().__init__(f"{len(self.problems)} problem(s): " + "; ".join(self.problems[:5]))


@dataclass
class EntityCounts:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    #: Operator- or reviewer-owned values that differ from the file and were kept.
    preserved: int = 0
    #: Rows present in the database but absent from the file. Never deleted.
    absent: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "inserted": self.inserted,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "preserved": self.preserved,
            "absent": self.absent,
        }


@dataclass
class RunReport:
    entities: dict[str, EntityCounts] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False

    def counts(self, name: str) -> EntityCounts:
        return self.entities.setdefault(name, EntityCounts())

    @property
    def changed(self) -> bool:
        return any(c.inserted or c.updated for c in self.entities.values())

    def as_dict(self) -> dict[str, object]:
        return {
            "dry_run": self.dry_run,
            "entities": {name: counts.as_dict() for name, counts in self.entities.items()},
            "warnings": list(self.warnings),
        }


def operator_database_url(settings: Settings) -> URL:
    """Operator commands use the migration connection when one is configured (as Alembic does)."""
    return make_url(settings.migration_database_url or settings.database_url)


def operator_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


async def take_reference_lock(session: TransactionSession) -> None:
    """Serialise every reference-data writer for the rest of the transaction."""
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": REFERENCE_LOCK_KEY})


__all__ = [
    "REFERENCE_LOCK_KEY",
    "EntityCounts",
    "OperatorRejectedError",
    "RunReport",
    "create_operator_engine",
    "operator_database_url",
    "operator_sessionmaker",
    "take_reference_lock",
]


def create_operator_engine(settings: Settings) -> AsyncEngine:
    """Engine for an operator command, bounded like the application engine."""
    return create_async_engine(
        operator_database_url(settings),
        pool_size=1,
        max_overflow=0,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={"timeout": settings.db_connect_timeout_seconds},
    )
