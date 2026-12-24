#!/usr/bin/env python3
"""Print sanitized PostgreSQL activity, lock, and blocker diagnostics.

The report deliberately excludes SQL text, bind values, credentials, and
application payloads. Network and query timeouts keep diagnostics bounded.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


async def collect(database_url: str, timeout_seconds: float = 5.0) -> dict[str, Any]:
    if not database_url:
        return {"available": False, "reason": "DATABASE_URL_unset"}

    milliseconds = max(500, int(timeout_seconds * 700))
    engine = create_async_engine(
        database_url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=min(timeout_seconds, 2.0),
        connect_args={
            "timeout": min(timeout_seconds, 3.0),
            "command_timeout": min(timeout_seconds, 3.0),
            "server_settings": {
                "statement_timeout": str(milliseconds),
                "lock_timeout": str(min(milliseconds, 1000)),
            },
        },
    )
    try:
        async with asyncio.timeout(timeout_seconds):
            async with engine.connect() as connection:
                summary = (
                    (
                        await connection.execute(
                            text(
                                "SELECT count(*) AS connections, "
                                "count(*) FILTER (WHERE state='active') AS active, "
                                "count(*) FILTER (WHERE wait_event_type='Lock') AS lock_waiters, "
                                "round(extract(epoch FROM max(clock_timestamp()-xact_start) "
                                "FILTER (WHERE xact_start IS NOT NULL))::numeric, 3) "
                                "::double precision AS oldest_transaction_seconds "
                                "FROM pg_stat_activity "
                                "WHERE datname=current_database() AND pid<>pg_backend_pid()"
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
                waits = (
                    (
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
                    )
                    .mappings()
                    .all()
                )
                blockers = (
                    (
                        await connection.execute(
                            text(
                                "SELECT a.pid AS waiting_pid, "
                                "pg_blocking_pids(a.pid) AS blocker_pids, "
                                "a.wait_event_type, a.wait_event, "
                                "round(extract(epoch FROM clock_timestamp()-a.query_start) "
                                "::numeric, 3)::double precision AS wait_seconds, "
                                "coalesce((SELECT c.relname FROM pg_locks l "
                                "LEFT JOIN pg_class c ON c.oid=l.relation "
                                "WHERE l.pid=a.pid AND NOT l.granted LIMIT 1), '<non-relation>') "
                                "AS relation "
                                "FROM pg_stat_activity a "
                                "WHERE a.datname=current_database() AND a.pid<>pg_backend_pid() "
                                "AND cardinality(pg_blocking_pids(a.pid))>0 "
                                "ORDER BY a.query_start NULLS LAST LIMIT 20"
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                ungranted = (
                    (
                        await connection.execute(
                            text(
                                "SELECT coalesce(c.relname, '<non-relation>') AS relation, "
                                "l.mode, count(*) AS lock_count "
                                "FROM pg_locks l LEFT JOIN pg_class c ON c.oid=l.relation "
                                "WHERE NOT l.granted AND l.pid IN ("
                                "SELECT pid FROM pg_stat_activity "
                                "WHERE datname=current_database() AND pid<>pg_backend_pid()) "
                                "GROUP BY c.relname, l.mode "
                                "ORDER BY lock_count DESC, relation, l.mode LIMIT 20"
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
        return {
            "available": True,
            "summary": dict(summary),
            "wait_events": [dict(row) for row in waits],
            "blocking_relationships": [
                {**dict(row), "blocker_pids": list(row["blocker_pids"])} for row in blockers
            ],
            "ungranted_locks": [dict(row) for row in ungranted],
        }
    except Exception as exc:  # Do not surface exception messages or connection details.
        return {"available": False, "error_type": type(exc).__name__}
    finally:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(1.0):
                await engine.dispose()


def _print_human(report: dict[str, Any]) -> None:
    if not report.get("available"):
        print(f"PostgreSQL activity unavailable: {report.get('error_type', report.get('reason'))}")
        return
    summary = report["summary"]
    print(
        "PostgreSQL activity (aggregate only): "
        f"connections={summary['connections']}, active={summary['active']}, "
        f"lock_waiters={summary['lock_waiters']}, "
        f"oldest_transaction_seconds={summary['oldest_transaction_seconds']}"
    )
    for item in report["wait_events"]:
        print(
            f"wait type={item['wait_event_type']} event={item['wait_event']} "
            f"backends={item['backends']}"
        )
    for item in report["blocking_relationships"]:
        print(
            f"blocking waiter_pid={item['waiting_pid']} blockers={item['blocker_pids']} "
            f"wait_type={item['wait_event_type']} wait_event={item['wait_event']} "
            f"wait_seconds={item['wait_seconds']} relation={item['relation']}"
        )
    for item in report["ungranted_locks"]:
        print(
            f"ungranted lock relation={item['relation']} mode={item['mode']} "
            f"count={item['lock_count']}"
        )


async def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit one sanitized JSON object")
    parser.add_argument("--timeout-seconds", type=float, default=5.0)
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    args = parser.parse_args(argv)
    report = await collect(args.database_url, max(1.0, args.timeout_seconds))
    if args.json:
        print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    else:
        _print_human(report)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
