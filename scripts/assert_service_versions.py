#!/usr/bin/env python
"""Assert the service versions this project is certified against.

CI runs the test matrix against service containers whose tags can float. This
check turns "we test on PostgreSQL 16 and Redis 7" from a claim about a YAML file
into a fact about the process that actually served the test run: it connects to
the configured services and fails if the runtime version is not one the suite is
certified on.

Certified:
* PostgreSQL 16 (the migration and idempotency suites use ``ON CONFLICT``, row
  locks and partial indexes, so the major version is load-bearing).
* Redis 7 in CI, Redis 6.2.14 in the local sandbox. Both are exercised: the
  rate-limiting script uses only commands available in 6.2, and CI asserts 7 so a
  regression against the newer server cannot hide.

Usage:
    python scripts/assert_service_versions.py            # check
    python scripts/assert_service_versions.py --json     # machine-readable

Exit code 0 means both services answered and matched. Anything else is a failure;
the script never reports success without a real connection.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

#: Major versions the test suite is certified against.
REQUIRED_POSTGRES_MAJOR = 16
#: Redis major versions the suite is certified against (local 6.2, CI 7).
CERTIFIED_REDIS_MAJORS = (6, 7)


async def _postgres_version(database_url: str) -> tuple[int, str]:
    engine = create_async_engine(database_url, connect_args={"timeout": 10})
    try:
        async with engine.connect() as connection:
            raw = (await connection.execute(text("SHOW server_version_num"))).scalar_one()
            pretty = (await connection.execute(text("SHOW server_version"))).scalar_one()
    finally:
        await engine.dispose()
    return int(str(raw)), str(pretty)


async def _redis_version(redis_url: str) -> str:
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.Redis.from_url(redis_url, socket_timeout=10)
    try:
        info = await client.info("server")
    finally:
        await client.aclose()
    return str(info["redis_version"])


async def _run(expect_redis_major: int | None) -> dict[str, object]:
    database_url = os.environ.get("DATABASE_URL", "")
    redis_url = os.environ.get("REDIS_URL", "")
    if not database_url or not redis_url:
        raise SystemExit(
            "DATABASE_URL and REDIS_URL must be set: run "
            'eval "$(bash scripts/sandbox_services.sh env)" locally, or let the '
            "CI workflow provide them."
        )

    postgres_num, postgres_pretty = await _postgres_version(database_url)
    postgres_major = postgres_num // 10000
    redis_pretty = await _redis_version(redis_url)
    redis_major = int(redis_pretty.split(".")[0])

    problems: list[str] = []
    if postgres_major != REQUIRED_POSTGRES_MAJOR:
        problems.append(
            f"PostgreSQL {postgres_pretty} (major {postgres_major}); "
            f"certified on {REQUIRED_POSTGRES_MAJOR}"
        )
    if redis_major not in CERTIFIED_REDIS_MAJORS:
        problems.append(
            f"Redis {redis_pretty} (major {redis_major}); certified on {CERTIFIED_REDIS_MAJORS}"
        )
    if expect_redis_major is not None and redis_major != expect_redis_major:
        problems.append(
            f"Redis {redis_pretty}; this environment declares major "
            f"{expect_redis_major} (set by CI, which runs 7)"
        )
    if problems:
        raise SystemExit("service version check failed:\n  - " + "\n  - ".join(problems))

    return {
        "postgres_version": postgres_pretty,
        "postgres_major": postgres_major,
        "redis_version": redis_pretty,
        "redis_major": redis_major,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--expect-redis-major",
        type=int,
        default=None,
        help="also require this specific Redis major (CI passes 7)",
    )
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)

    result = asyncio.run(_run(args.expect_redis_major))
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(f"PASS PostgreSQL {result['postgres_version']}, Redis {result['redis_version']}")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    sys.exit(main())
