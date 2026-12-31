"""Provision a reviewed AI price catalogue (Prompt 19 §2). Operator use only.

Dry run by default: prints the rows that would be written. ``--apply`` writes them after the
operator types PROVISION. Requires the explicit migration (owner) database URL and an interactive
terminal. Runtime credentials cannot write price versions, and no request path calls this.

Example:
    python scripts/provision_ai_price.py --catalogue sarvam-saaras-v4-stt-payg \
        --verified-on 2026-12-29 --reason "Reviewed official pricing page" --apply
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys

from app.core.clock import SystemClock
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.uow import UnitOfWork
from app.modules.ai.price_provisioning import CATALOGUES, catalogue_versions, provision_catalogue
from app.modules.reference.operator import create_operator_engine, operator_sessionmaker


async def _apply(catalogue: str, verified_on: dt.date, reason: str) -> list[dict[str, str]]:
    settings = get_settings()
    engine = create_operator_engine(settings)
    try:
        async with UnitOfWork(operator_sessionmaker(engine)) as uow:
            return await provision_catalogue(
                uow.session,
                catalogue=catalogue,
                verified_on=verified_on,
                now=SystemClock().now(),
                reason=reason,
            )
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalogue", required=True, choices=sorted(CATALOGUES))
    parser.add_argument("--verified-on", required=True, type=dt.date.fromisoformat)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        versions = catalogue_versions(args.catalogue, verified_on=args.verified_on)
        for version in versions:
            print(
                f"{version.provider} {version.model} {version.feature.value} "
                f"{version.billing_unit.value} rate_micro_inr={version.rate_micro_inr} "
                f"effective_from={version.effective_from.isoformat()} "
                f"expires_at={version.expires_at.isoformat() if version.expires_at else 'none'} "
                f"verified_on={version.verified_on.isoformat()} source={version.source_url}"
            )
        if not args.apply:
            print("Dry run. Nothing written. Re-run with --apply to provision.")
            return
        settings = get_settings()
        if not settings.migration_database_url or not sys.stdin.isatty():
            raise RuntimeError("Interactive terminal and explicit operator database URL required")
        if input("Type PROVISION to write these rows: ") != "PROVISION":
            raise ValueError("Provisioning cancelled")
        results = asyncio.run(_apply(args.catalogue, args.verified_on, args.reason))
        for result in results:
            print(f"{result['state']} {result['price_version_id']}")
    except (AppError, RuntimeError, ValueError):
        raise SystemExit("Price provisioning refused") from None


if __name__ == "__main__":
    main()
