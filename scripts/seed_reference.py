#!/usr/bin/env python
"""Seed trades, employer categories and default settings (Prompt 03, D5/D4/D8).

Idempotent: a rerun reports zero inserts and zero updates, and UUIDs never change.
Operator values in ``settings`` and reviewed translations are never overwritten.
Nothing is deleted. See docs/DATA_IMPORT.md.

Usage:
    make seed
    .venv/bin/python scripts/seed_reference.py [--dry-run]

Exit status: 0 success (including a no-op rerun), 1 refused (nothing was written),
3 operational failure (database or Redis unreachable).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from app.core.config import get_settings
from app.core.redis import create_redis
from app.modules.reference.operator import (
    OperatorRejectedError,
    create_operator_engine,
    operator_sessionmaker,
)
from app.modules.reference.seed import run_seed
from app.modules.reference.settings_service import publish_invalidation

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_OPERATIONAL = 3


async def _main(dry_run: bool) -> int:
    settings = get_settings()
    engine = create_operator_engine(settings)
    try:
        try:
            report = await run_seed(operator_sessionmaker(engine), apply=not dry_run)
        except OperatorRejectedError as exc:
            print(json.dumps({"ok": False, "rejected": exc.problems}, ensure_ascii=False, indent=2))
            return EXIT_REFUSED
        result = {"ok": True, **report.as_dict()}
        if report.changed and not dry_run:
            redis_client = create_redis(settings)
            try:
                result["invalidation_published"] = await publish_invalidation(redis_client)
            finally:
                await redis_client.aclose()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return EXIT_OK
    except Exception as exc:
        print(
            json.dumps({"ok": False, "error": type(exc).__name__, "detail": "see logs"}),
            file=sys.stderr,
        )
        return EXIT_OPERATIONAL
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--dry-run", action="store_true", help="plan and report; write nothing")
    args = parser.parse_args(argv)
    return asyncio.run(_main(dry_run=args.dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
