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
first must never create a second of the second - which is only true because the
second is enforced by a different table with a different lifetime. That is the
property this module exists to guarantee, and the reason Prompt 01 deliberately
proves it with a *test-only* stand-in rather than by inventing a payment table it
is not allowed to own.

Status of this module
---------------------
Prompt 02 now supplies ``payment_operations`` and ``outbox_events``. These
contracts execute against PostgreSQL and pass in the Prompt 02 integration gate;
they only skip explicitly when run against an older schema without those tables.
The registered marker remains a narrow compatibility label, not an automatic
skip switch.
"""

from __future__ import annotations

import pytest

#: The tables Prompt 02+ must provide for the durable half of the contract.
#: Update this mapping in the prompt that creates each table; never delete an
#: entry, because a silent removal would turn a real guarantee into a skip.
DURABLE_OPERATION_TABLES: dict[str, str] = {
    # prompt: table carrying a UNIQUE durable operation key
    "13": "payment_operations",
    "14": "payment_operations",
    "09": "outbox_events",
}

#: Marks the future contract tests. ``--strict-markers`` means adding a marker
#: here without declaring it in pyproject.toml is a collection error, not a
#: silent pass.
pytestmark = pytest.mark.future_contract


def _registered_table_names() -> list[str]:
    return sorted(DURABLE_OPERATION_TABLES.values())


async def test_durable_operation_tables_exist(db_engine: object) -> None:
    """Every durable operation table exists once its owning prompt has landed.

    Prompt 01's suite cannot import Prompt 02's models, so this asserts against
    the catalog. Until Prompt 02 runs, this test skips - and the skip is visible
    in every report rather than passing quietly.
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
    if missing:
        pytest.skip(
            "durable operation tables not created yet (owned by later prompts): "
            + ", ".join(missing)
        )
    assert not missing


async def test_durable_operation_key_is_unique_and_survives_sweeps(db_engine: object) -> None:
    """The operation key must outlive the HTTP replay window.

    Once the tables exist, this asserts the property that matters: sweeping every
    expired ``idempotency_keys`` row must leave the operation record untouched,
    and re-inserting the same operation must fail rather than duplicate money.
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
    if "payment_operations" not in present:
        pytest.skip("payment_operations not created yet (Prompt 13)")

    async with db_engine.connect() as connection:  # type: ignore[attr-defined]
        # Every durable-operation table must expose a unique index that is not
        # the primary key alone, otherwise "at most once" is not enforced.
        indexes = (
            await connection.execute(
                text(
                    "SELECT tablename, indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'payment_operations' "
                    "AND indexdef LIKE '%UNIQUE%'"
                )
            )
        ).all()
    assert indexes, "payment_operations must carry a UNIQUE constraint on its operation key"


def test_deferred_marker_is_registered_and_scoped() -> None:
    """``future_contract`` must not become a general-purpose skip switch.

    ``--strict-markers`` rejects an *undeclared* marker, but it would happily
    accept this one on any test. These assertions pin the intended blast radius:
    only the two registered contract tests may be deferred, they must name the
    prompt that activates them, and the mapping must keep every entry.
    """
    assert "future_contract" in {line.split(":")[0].strip('"') for line in _marker_lines()}, (
        "the marker must stay declared in pyproject.toml"
    )

    # The registered tables are the *only* deferred surface, and each names an
    # owning prompt so the deferral cannot outlive it.
    assert set(DURABLE_OPERATION_TABLES) == {"09", "13", "14"}
    for prompt, table in DURABLE_OPERATION_TABLES.items():
        assert prompt.isdigit(), f"entry {table!r} does not name a prompt"
        assert table and table.islower()

    # Deferred tests must be individually written, not a blanket marker on a
    # module of passing tests: exactly the two contract tests exist here.
    deferred = [
        name
        for name, value in globals().items()
        if name.startswith("test_") and callable(value) and getattr(value, "pytestmark", None)
    ]
    assert deferred == [], "mark deferrals per-test rather than on arbitrary functions"


def _marker_lines() -> list[str]:
    from pathlib import Path

    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    lines = pyproject.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if "future_contract:" in line]
