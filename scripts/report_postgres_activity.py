#!/usr/bin/env python3
"""Print a small, sanitized PostgreSQL activity snapshot for failed CI jobs.

No query text, bind values, credentials, or application payloads are selected.
The report is advisory and never changes pytest's exit status.
"""

from __future__ import annotations

import asyncio
import os
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


async def report() -> int:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("PostgreSQL diagnostics unavailable: DATABASE_URL is unset.")
        return 0
    engine = create_async_engine(database_url, pool_pre_ping=True)
    try:
        async with engine.connect() as connection:
            summary = (
                await connection.execute(
                    text(
                        "SELECT count(*) AS connections, "
                        "count(*) FILTER (WHERE state='active') AS active, "
                        "count(*) FILTER (WHERE wait_event_type='Lock') AS lock_waiters, "
                        "max(clock_timestamp()-xact_start) FILTER "
                        "(WHERE xact_start IS NOT NULL) AS oldest_transaction "
                        "FROM pg_stat_activity "
                        "WHERE datname=current_database() AND pid<>pg_backend_pid()"
                    )
                )
            ).one()
            print(
                "PostgreSQL activity (aggregate only): "
                f"connections={summary.connections}, active={summary.active}, "
                f"lock_waiters={summary.lock_waiters}, "
                f"oldest_transaction={summary.oldest_transaction}"
            )
            waits = (
                await connection.execute(
                    text(
                        "SELECT wait_event_type, wait_event, count(*) AS backends "
                        "FROM pg_stat_activity "
                        "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                        "AND wait_event_type IS NOT NULL "
                        "GROUP BY wait_event_type, wait_event "
                        "ORDER BY wait_event_type, wait_event LIMIT 20"
                    )
                )
            ).all()
            for wait_type, wait_event, count in waits:
                print(f"wait type={wait_type} event={wait_event} backends={count}")
            locks = (
                await connection.execute(
                    text(
                        "SELECT coalesce(c.relname, '<non-relation>') AS relation, "
                        "l.mode, count(*) AS lock_count "
                        "FROM pg_locks l LEFT JOIN pg_class c ON c.oid=l.relation "
                        "WHERE NOT l.granted "
                        "GROUP BY c.relname, l.mode "
                        "ORDER BY lock_count DESC, relation, l.mode LIMIT 20"
                    )
                )
            ).all()
            for relation, mode, count in locks:
                print(f"ungranted lock relation={relation} mode={mode} count={count}")
    except Exception as exc:  # diagnostics must not mask the original failure
        print(
            f"PostgreSQL diagnostics unavailable ({type(exc).__name__}); original failure retained."
        )
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(report()))
