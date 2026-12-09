"""Trusted operator-only first two administrators and reviewer identity attestations."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
import uuid
import warnings

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import hash_password
from app.modules.admin_auth.bootstrap import apply_operator_change
from app.modules.admin_auth.credentials import validate_password


def run(attest: bool) -> None:
    settings = get_settings()
    if not settings.migration_database_url or not sys.stdin.isatty():
        raise RuntimeError("Interactive terminal and explicit operator database URL required")
    email = input("Administrator email: ").strip().casefold()
    if not email or "@" not in email or len(email) > 255:
        raise ValueError("Invalid administrator email")
    name = ""
    digest = ""
    linked = None
    if attest:
        if input("Independently verified association? Type ATTEST: ") != "ATTEST":
            raise ValueError("Attestation cancelled")
        value = input(
            "Verified marketplace user UUID (or NONE if independently confirmed absent): "
        )
        linked = None if value == "NONE" else uuid.UUID(value)
    else:
        name = input("Named administrator: ").strip()
        if not 1 <= len(name) <= 200:
            raise ValueError("Invalid administrator name")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Password (administrator enters privately): ")
            if password != getpass.getpass("Confirm password: "):
                raise ValueError("Passwords differ")
        validate_password(password)
        digest = hash_password(password)
    asyncio.run(apply_operator_change(settings, attest, email, name, digest, linked))
    print("Administrator operation committed.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--attest-review-identity", action="store_true")
    try:
        run(parser.parse_args().attest_review_identity)
    except (AppError, RuntimeError, ValueError, getpass.GetPassWarning):
        raise SystemExit("Administrator operation refused") from None


if __name__ == "__main__":
    main()
