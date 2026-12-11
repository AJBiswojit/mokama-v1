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
            # Current linear head (Prompt 11); this test pins that the auth
            # migration chain lives at the shared head without forking.
            assert revision == "e91f4d0a72c3"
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
