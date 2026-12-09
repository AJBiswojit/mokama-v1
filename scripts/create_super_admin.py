"""Trusted operator-only first two administrators and reviewer identity attestations."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
import uuid
import warnings

from app.core.clock import SystemClock
from app.core.config import Settings, get_settings
from app.core.errors import AppError, Conflict, NotFound
from app.core.security import hash_password
from app.core.uow import UnitOfWork
from app.db.models.identity import AdminUser
from app.modules.admin_auth import repository as repo
from app.modules.admin_auth.audit import audit
from app.modules.admin_auth.credentials import validate_password
from app.modules.reference.operator import create_operator_engine, operator_sessionmaker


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
    asyncio.run(commit(settings, attest, email, name, digest, linked))


async def commit(
    settings: Settings, attest: bool, email: str, name: str, digest: str, linked: uuid.UUID | None
) -> None:
    engine = create_operator_engine(settings)
    try:
        async with UnitOfWork(operator_sessionmaker(engine)) as uow:
            await repo.lock_admin_changes(uow.session)
            now = SystemClock().now()
            if attest:
                prior = await repo.by_email(uow.session, email)
                if prior is None or (row := await repo.account(uow.session, prior.id)) is None:
                    raise NotFound()
                row.linked_user_id = linked
                row.review_identity_attested = True
                action = "admin.reviewer_identity_attested"
            else:
                existing = await repo.admins(uow.session)
                if len(existing) >= 2 or any(row.role != "super_admin" for row in existing):
                    raise Conflict()
                if await repo.by_email(uow.session, email):
                    raise Conflict()
                row = AdminUser(
                    id=uuid.uuid4(),
                    email=email,
                    full_name=name,
                    password_hash=digest,
                    role="super_admin",
                )
                uow.session.raw.add(row)
                action = "admin.operator_bootstrap"
            audit(
                uow.session, actor=None, action=action, entity="admin_user", target=row.id, now=now
            )
        print("Administrator operation committed.")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--attest-review-identity", action="store_true")
    try:
        run(parser.parse_args().attest_review_identity)
    except (AppError, RuntimeError, ValueError, getpass.GetPassWarning):
        raise SystemExit("Administrator operation refused") from None


if __name__ == "__main__":
    main()
