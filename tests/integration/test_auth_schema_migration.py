from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration


async def test_auth_migration_adds_session_proof_and_recovery_cooldown(
    migrated_test_database: str,
) -> None:
    engine = create_async_engine(migrated_test_database)
    try:
        async with engine.connect() as connection:
            revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
            # Current linear head (Prompt 19 AI accounting, owner-approved 0013).
            # Supersedes the attendance head 0012 and the Prompt 18 head 0011; auth history
            # remains on the shared migration chain without a fork.
            assert revision == "0013_ai_module"
            session_columns = set(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema='public' AND table_name='auth_sessions'"
                        )
                    )
                ).scalars()
            )
            recovery_columns = set(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema='public' AND table_name='phone_change_requests'"
                        )
                    )
                ).scalars()
            )
            assert "auth_method" in session_columns
            assert "not_before" in recovery_columns
            assert (
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM pg_constraint "
                        "WHERE conname='ck_auth_sessions_auth_method_valid'"
                    )
                )
                == 1
            )
    finally:
        await engine.dispose()
