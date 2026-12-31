"""Manage reviewed AI price versions (Prompt 19 §2, owner decision D-19-J). Operator use only.

Actions:

- ``provision`` (default): write the catalogue's versions for the first time.
- ``reverify``: record a fresh verification of the same rates, ending the predecessor at
  ``--effective-from``. Rates must be identical to the predecessor's.
- ``replace``: end the predecessor at ``--effective-from`` and start the catalogue successor there.
- ``suspend``: end the predecessor now, so that new admissions stop until a successor starts.

Dry run by default: prints the plan and writes nothing. ``--apply`` writes after the operator types
PROVISION. It requires the explicit migration (owner) database URL and an interactive terminal.
Runtime credentials cannot write price versions, and no request path calls this.

Examples:
    python scripts/provision_ai_price.py --catalogue sarvam-saaras-v4-stt-payg \\
        --verified-on 2026-12-29 --reason "Reviewed official pricing page" --apply
    python scripts/provision_ai_price.py --action reverify --predecessor-id <uuid> \\
        --catalogue sarvam-saaras-v4-stt-payg --verified-on 2027-02-01 \\
        --effective-from 2027-02-01T00:00:00+05:30 --reason "Re-reviewed pricing page" --apply
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import datetime as dt
import sys
import uuid

from app.core.clock import SystemClock
from app.core.config import get_settings
from app.core.uow import UnitOfWork
from app.modules.ai.price_provisioning import (
    CATALOGUES,
    catalogue_versions,
    provision_catalogue,
    replace_price,
    reverify_price,
    suspend_price,
)
from app.modules.ai.pricing import PriceVersion, PriceVersionInvalidError
from app.modules.reference.operator import create_operator_engine, operator_sessionmaker

ACTIONS = ("provision", "reverify", "replace", "suspend")


def _successor(catalogue: str, verified_on: dt.date, effective_from: dt.datetime) -> PriceVersion:
    versions = catalogue_versions(catalogue, verified_on=verified_on)
    if len(versions) != 1:
        raise PriceVersionInvalidError("single_version_catalogue_required")
    return dataclasses.replace(versions[0], effective_from=effective_from)


async def _apply(args: argparse.Namespace) -> list[dict[str, str]]:
    settings = get_settings()
    engine = create_operator_engine(settings)
    try:
        async with UnitOfWork(operator_sessionmaker(engine)) as uow:
            now = SystemClock().now()
            if args.action == "provision":
                return await provision_catalogue(
                    uow.session,
                    catalogue=args.catalogue,
                    verified_on=args.verified_on,
                    now=now,
                    reason=args.reason,
                )
            if args.action == "suspend":
                return [
                    await suspend_price(
                        uow.session,
                        predecessor_id=args.predecessor_id,
                        now=now,
                        reason=args.reason,
                    )
                ]
            successor = _successor(args.catalogue, args.verified_on, args.effective_from)
            action = reverify_price if args.action == "reverify" else replace_price
            return [
                await action(
                    uow.session,
                    predecessor_id=args.predecessor_id,
                    successor=successor,
                    now=now,
                    reason=args.reason,
                )
            ]
    finally:
        await engine.dispose()


def _describe(args: argparse.Namespace) -> None:
    if args.action == "suspend":
        print(f"suspend predecessor={args.predecessor_id} effective_until=now")
        return
    versions = (
        catalogue_versions(args.catalogue, verified_on=args.verified_on)
        if args.action == "provision"
        else [_successor(args.catalogue, args.verified_on, args.effective_from)]
    )
    for version in versions:
        print(
            f"{args.action} {version.provider} {version.model} {version.feature.value} "
            f"{version.billing_unit.value} rate_micro_inr={version.rate_micro_inr} "
            f"effective_from={version.effective_from.isoformat()} "
            f"expires_at={version.expires_at.isoformat() if version.expires_at else 'none'} "
            f"verified_on={version.verified_on.isoformat()} source={version.source_url}"
        )
        if args.action in {"reverify", "replace"}:
            print(f"predecessor={args.predecessor_id}")


def _validate(args: argparse.Namespace) -> None:
    if args.action in {"reverify", "replace", "suspend"} and args.predecessor_id is None:
        raise ValueError("predecessor id required")
    if args.action in {"reverify", "replace"}:
        if args.catalogue is None or args.effective_from is None or args.verified_on is None:
            raise ValueError("catalogue, verified-on and effective-from required")
        if args.effective_from.tzinfo is None:
            raise ValueError("effective-from must be timezone-aware")
    if args.action == "provision" and (args.catalogue is None or args.verified_on is None):
        raise ValueError("catalogue and verified-on required")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=ACTIONS, default="provision")
    parser.add_argument("--catalogue", choices=sorted(CATALOGUES))
    parser.add_argument("--verified-on", type=dt.date.fromisoformat)
    parser.add_argument("--predecessor-id", type=uuid.UUID)
    parser.add_argument("--effective-from", type=dt.datetime.fromisoformat)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        _validate(args)
        _describe(args)
        if not args.apply:
            print("Dry run. Nothing written. Re-run with --apply to write.")
            return
        settings = get_settings()
        if not settings.migration_database_url or not sys.stdin.isatty():
            raise RuntimeError("Interactive terminal and explicit operator database URL required")
        if input("Type PROVISION to write these rows: ") != "PROVISION":
            raise ValueError("Provisioning cancelled")
        results = asyncio.run(_apply(args))
        for result in results:
            print(" ".join(f"{key}={value}" for key, value in result.items()))
    except Exception:
        # No traceback: database errors can echo connection details, and the operator URL must
        # never reach the terminal or logs.
        raise SystemExit("Price provisioning refused") from None


if __name__ == "__main__":
    main()
