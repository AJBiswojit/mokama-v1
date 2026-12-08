#!/usr/bin/env python
"""Import states, districts and blocks from a verified LGD dataset (Prompt 03, D2).

The dataset directory must hold ``manifest.json`` and the CSV files described in
docs/DATA_IMPORT.md. The whole dataset is validated before the first write. A
rejected row rejects the run: nothing is written and the exit status is 1.

Usage:
    make import-locations                       # data/locations
    make import-locations DATASET_DIR=/path DRY_RUN=1
    .venv/bin/python scripts/import_locations.py --dataset-dir data/locations

``--allow-synthetic`` accepts a dataset marked ``"synthetic": true``. It exists for
tests and local development only, and it is refused when APP_ENV=prod.

Exit status: 0 success (including a no-op rerun), 1 refused (nothing was written),
2 usage error, 3 operational failure.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from app.core.config import AppEnv, get_settings
from app.core.redis import create_redis
from app.modules.reference.geography_import import describe_manifest, load_manifest, run_import
from app.modules.reference.operator import (
    OperatorRejectedError,
    create_operator_engine,
    operator_sessionmaker,
)
from app.modules.reference.settings_service import publish_invalidation

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_OPERATIONAL = 3


async def _main(directory: Path, *, dry_run: bool, allow_synthetic: bool) -> int:
    settings = get_settings()
    if allow_synthetic and settings.app_env is AppEnv.PROD:
        print(json.dumps({"ok": False, "rejected": ["--allow-synthetic is refused in prod"]}))
        return EXIT_USAGE
    engine = create_operator_engine(settings)
    try:
        manifest = load_manifest(directory)
        report = await run_import(
            operator_sessionmaker(engine),
            directory,
            apply=not dry_run,
            allow_synthetic=allow_synthetic,
        )
        result = {
            "ok": True,
            "manifest": describe_manifest(manifest),
            **report.as_dict(),
        }
        if report.changed and not dry_run:
            redis_client = create_redis(settings)
            try:
                result["invalidation_published"] = await publish_invalidation(redis_client)
            finally:
                await redis_client.aclose()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return EXIT_OK
    except OperatorRejectedError as exc:
        print(json.dumps({"ok": False, "rejected": exc.problems}, ensure_ascii=False, indent=2))
        return EXIT_REFUSED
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
    parser.add_argument("--dataset-dir", type=Path, default=Path("data/locations"))
    parser.add_argument("--dry-run", action="store_true", help="validate and plan; write nothing")
    parser.add_argument(
        "--allow-synthetic",
        action="store_true",
        help="accept a dataset marked synthetic (tests and development only)",
    )
    args = parser.parse_args(argv)
    return asyncio.run(
        _main(args.dataset_dir, dry_run=args.dry_run, allow_synthetic=args.allow_synthetic)
    )


if __name__ == "__main__":
    raise SystemExit(main())
