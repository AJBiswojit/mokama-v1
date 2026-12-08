#!/usr/bin/env python3
"""Pre-flight check for the test environment.

Run by ``make test-sandbox`` and by CI before pytest. It fails closed:

* the test database must be an isolated test database (Part M8),
* the Redis URL must point at the test namespace (database 1),
* with ``--require-services``, both services must actually answer.

This is the executable counterpart to :mod:`app.core.testguards`; keeping it a
script means CI can call it before any test code is imported.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.testguards import (
    UnsafeTestTargetError,
    assert_safe_test_database,
    assert_safe_test_redis,
    redis_db_index_from_url,
)

OK = "PASS"
FAIL = "FAIL"


def _host_port(url: str, default_port: int) -> tuple[str, int]:
    if "://" not in url:
        return "127.0.0.1", default_port
    parts = urlsplit(url)
    return parts.hostname or "127.0.0.1", parts.port or default_port


def _tcp_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


async def _postgres_ok(url: str) -> tuple[bool, str]:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(url, connect_args={"timeout": 3})
    try:
        async with engine.connect() as connection:
            version = (await connection.execute(text("SHOW server_version"))).scalar_one()
            extensions = (
                await connection.execute(
                    text(
                        "SELECT count(*) FROM pg_extension WHERE extname IN "
                        "('pgcrypto','btree_gist','pg_trgm','citext')"
                    )
                )
            ).scalar_one()
        if int(extensions) != 4:
            return False, f"PostgreSQL {version} but only {extensions}/4 required extensions"
        return True, f"PostgreSQL {version}, 4/4 extensions"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}"
    finally:
        await engine.dispose()


async def _redis_ok(url: str) -> tuple[bool, str]:
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)
    try:
        await client.ping()
        info = await client.info(section="server")
        return True, f"Redis {info.get('redis_version')} db={redis_db_index_from_url(url)}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}"
    finally:
        await client.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-services", action="store_true")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--redis-url", default=os.environ.get("REDIS_URL", ""))
    args = parser.parse_args(argv)

    failures: list[str] = []

    if not args.database_url:
        failures.append("DATABASE_URL is not set")
        db_name = ""
    else:
        try:
            db_name = assert_safe_test_database(args.database_url)
            print(f"{OK} isolated test database: {db_name}")
        except UnsafeTestTargetError as exc:
            failures.append(str(exc))
            db_name = ""

    if not args.redis_url:
        failures.append("REDIS_URL is not set")
    else:
        try:
            index = assert_safe_test_redis(args.redis_url)
            print(f"{OK} isolated Redis namespace: db {index}")
        except UnsafeTestTargetError as exc:
            failures.append(str(exc))

    if db_name and db_name.startswith("mokama_dev"):
        failures.append("refusing to run tests against the development database")

    if args.require_services and not failures:
        pg_host, pg_port = _host_port(args.database_url, 5432)
        redis_host, redis_port = _host_port(args.redis_url, 6379)
        if not _tcp_reachable(pg_host, pg_port):
            failures.append(f"PostgreSQL is not listening on {pg_host}:{pg_port}")
        else:
            ok, detail = asyncio.run(_postgres_ok(args.database_url))
            print(f"{OK if ok else FAIL} postgres: {detail}")
            if not ok:
                failures.append("PostgreSQL check failed")
        if not _tcp_reachable(redis_host, redis_port):
            failures.append(f"Redis is not listening on {redis_host}:{redis_port}")
        else:
            ok, detail = asyncio.run(_redis_ok(args.redis_url))
            print(f"{OK if ok else FAIL} redis: {detail}")
            if not ok:
                failures.append("Redis check failed")

    if failures:
        print()
        for failure in failures:
            print(f"{FAIL} {failure}", file=sys.stderr)
        print(
            "\nhint: bash scripts/sandbox_services.sh start && "
            'eval "$(bash scripts/sandbox_services.sh env)"',
            file=sys.stderr,
        )
        return 1
    print("\ntest environment ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
