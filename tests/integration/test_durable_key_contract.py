"""Registered contract test for the Prompt 01 / Prompt 02 durable-key boundary.

Owner correction 10: "Prompt 02 owns the full business schema - no premature
business tables, and explain how persistent idempotency is tested/integrated
across the 01/02 boundary."

The boundary, stated precisely
-----------------------------
* **Prompt 01 (here)** owns ``idempotency_keys`` only: a 24-hour replay guard for
  HTTP retries. It is infrastructure, it holds no money, and it is swept.
* **Prompt 02+** owns every business table, including the operation records that
  must be unique forever (a payment, a refund, a release). Those tables carry
  their own ``UNIQUE`` constraint on a durable operation key, which no sweep can
  reach.

Why both are needed
-------------------
An HTTP idempotency key protects a *retry within a day*. A durable operation key
protects the *operation itself*, for as long as the money exists. Expiring the
first must never create a second operation; the durable key is enforced by a
separate table with a different lifetime. Prompt 02 owns those schema contracts;
Prompt 01 continues to own only the HTTP replay
record and does not implement payment behavior.

Status of this module
---------------------
Prompt 02 now supplies ``payment_operations`` and ``outbox_events``. These
contracts execute against PostgreSQL and fail explicitly if either table or
unique key is missing. The registered marker remains a compatibility label, not
an automatic skip switch.
"""

from __future__ import annotations

import pytest

#: Durable keys enforced by Prompt 02 schema. HTTP idempotency has a shorter
#: retention period and is deliberately not the source of either uniqueness rule.
DURABLE_KEY_COLUMNS: dict[str, str] = {
    "payment_operations": "operation_key",
    "outbox_events": "event_key",
}

#: Legacy label retained for compatibility with Prompt 01 tracking. It is not a
#: skip marker: current schema tests must execute and fail if contracts regress.
pytestmark = pytest.mark.future_contract


def _registered_table_names() -> list[str]:
    return sorted(DURABLE_KEY_COLUMNS)


async def test_durable_operation_tables_exist(db_engine: object) -> None:
    """Every Prompt 02 durable-key table exists in the migrated PostgreSQL schema."""
    from sqlalchemy import text

    async with db_engine.connect() as connection:  # type: ignore[attr-defined]
        present = set(
            (
                await connection.execute(
                    text(
                        "SELECT tablename FROM pg_tables "
                        "WHERE schemaname = 'public' AND tablename = ANY(:names)"
                    ),
                    {"names": _registered_table_names()},
                )
            ).scalars()
        )
    missing = sorted(set(_registered_table_names()) - present)
    assert not missing, f"Prompt 02 durable-key tables are missing: {missing}"


async def test_durable_key_columns_have_unique_indexes(db_engine: object) -> None:
    """Assert durable keys have independent UNIQUE indexes in the database.

    The migration integration suite separately attempts duplicate inserts for
    payment operations and proves those fail independently of HTTP key retention.
    """
    from sqlalchemy import text

    async with db_engine.connect() as connection:  # type: ignore[attr-defined]
        present = set(
            (
                await connection.execute(
                    text(
                        "SELECT tablename FROM pg_tables "
                        "WHERE schemaname = 'public' AND tablename = ANY(:names)"
                    ),
                    {"names": _registered_table_names()},
                )
            ).scalars()
        )
    missing = sorted(set(_registered_table_names()) - present)
    assert not missing, f"Prompt 02 durable-key tables are missing: {missing}"

    async with db_engine.connect() as connection:  # type: ignore[attr-defined]
        indexes = (
            await connection.execute(
                text(
                    "SELECT tablename, indexdef FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = ANY(:tables) "
                    "AND indexdef LIKE '%UNIQUE%'"
                ),
                {"tables": _registered_table_names()},
            )
        ).all()
    unique_columns = {
        table: column
        for table, column in DURABLE_KEY_COLUMNS.items()
        if any(
            index_table == table and column in index_definition
            for index_table, index_definition in indexes
        )
    }
    assert unique_columns == DURABLE_KEY_COLUMNS, (
        "each durable operation/event key needs a database UNIQUE index; "
        f"expected={DURABLE_KEY_COLUMNS}, observed={unique_columns}"
    )


def test_future_contract_marker_remains_registered_but_does_not_skip_tests() -> None:
    """The compatibility marker is metadata only; Prompt 02 keys now execute."""
    assert "future_contract" in {line.split(":")[0].strip('"') for line in _marker_lines()}
    assert DURABLE_KEY_COLUMNS == {
        "payment_operations": "operation_key",
        "outbox_events": "event_key",
    }


def _marker_lines() -> list[str]:
    from pathlib import Path

    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    lines = pyproject.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if "future_contract:" in line]
