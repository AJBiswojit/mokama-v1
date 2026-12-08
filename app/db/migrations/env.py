"""Alembic environment.

Prompt 00 has no models yet (the schema starts in Prompt 02), so
``target_metadata`` is empty and ``alembic revision --autogenerate`` produces
nothing until models and ``Base.metadata`` exist. The value of shipping this
file now is that ``alembic upgrade head`` on an empty database is already a
checked operation, and the database URL comes from validated settings rather
than a duplicated string in ``alembic.ini``.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import get_settings

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

#: Prompt 01 owns the ``idempotency_keys`` infrastructure table; Prompt 02 adds
#: the business models to this same metadata. Importing the package (rather than
#: each module) keeps a future model from being silently invisible to
#: ``--autogenerate``, which would make Alembic produce an empty migration.
import app.db.models  # noqa: F401  - registers every model on Base.metadata
from app.db.base import Base

target_metadata = Base.metadata


def _database_url() -> str:
    """Resolve the migration target from validated settings.

    Alembic CLI runs are operational commands: point them at DEV_DATABASE_URL
    (or DATABASE_URL) explicitly, never at a production URL by accident.
    """
    settings = get_settings()
    migration_url = settings.migration_database_url
    if migration_url:
        return migration_url
    return config.get_main_option("sqlalchemy.url") or settings.database_url


def run_migrations_offline() -> None:
    """Emit SQL to stdout without a DBAPI connection."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """Run migrations against the configured async engine."""
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _database_url()
    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(_do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
