"""Concurrent operator writes against real PostgreSQL (Prompt 03, D2/D5/D8).

Acceptance covered: simultaneous seed and import runs never create duplicate
identities, never change an existing UUID, never commit a partial import, never
overwrite an operator or reviewed translation, and never write a dataset that
failed validation.

Each writer runs in its own session and connection. The advisory lock is the
serialisation point. The race tests depend on an operator edit that is committed
while a writer is in flight, so they reproduce the lost-update window
deterministically: the operator holds a row lock, the writer blocks on it, and
the operator commits.
"""

from __future__ import annotations

import asyncio
import shutil
import uuid
from pathlib import Path
from typing import Any

import pytest
from app.modules.reference.geography_import import run_import
from app.modules.reference.operator import OperatorRejectedError, take_reference_lock
from app.modules.reference.seed import run_seed
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.integration

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "locations_synthetic"
#: Trade in Appendix B whose Hindi name is supplied by the seed file.
SEEDED_TRADE = "mason"
#: Synthetic district whose Hindi name is supplied by the synthetic fixture.
SYNTHETIC_DISTRICT_LGD = "90012"
#: How long a writer is given to reach the lock or row wait before we check it is blocked.
BLOCKED_FOR_SECONDS = 0.5


@pytest.fixture(autouse=True)
def _empty_reference_tables(truncate_tables: None) -> None:
    """Start from empty tables; ``truncate_tables`` cleans up after each test."""
    return None


def _copy_fixture(target: Path) -> Path:
    shutil.copytree(FIXTURE, target)
    return target


async def _scalar(sessionmaker: Any, sql: str, params: dict[str, Any] | None = None) -> Any:
    async with sessionmaker() as session:
        return await session.scalar(text(sql), params or {})


async def _execute(sessionmaker: Any, sql: str, params: dict[str, Any]) -> None:
    async with sessionmaker() as session, session.begin():
        await session.execute(text(sql), params)


async def _trade_translation(sessionmaker: Any, slug: str) -> tuple[str | None, str]:
    async with sessionmaker() as session:
        row = (
            await session.execute(
                text("SELECT name_hi, name_hi_review FROM trades WHERE slug = :slug"),
                {"slug": slug},
            )
        ).one()
    return row.name_hi, row.name_hi_review


async def _district_translation(sessionmaker: Any, lgd_code: str) -> tuple[str | None, str]:
    async with sessionmaker() as session:
        row = (
            await session.execute(
                text("SELECT name_hi, name_hi_review FROM districts WHERE lgd_code = :code"),
                {"code": lgd_code},
            )
        ).one()
    return row.name_hi, row.name_hi_review


async def _identities(sessionmaker: Any) -> dict[str, dict[str, str]]:
    """Map of natural key to UUID for every reference row, for stability checks."""
    out: dict[str, dict[str, str]] = {}
    async with sessionmaker() as session:
        for table, key in (
            ("trades", "slug"),
            ("employer_categories", "slug"),
            ("states", "lgd_code"),
            ("districts", "lgd_code"),
            ("blocks", "lgd_code"),
        ):
            rows = (await session.execute(text(f"SELECT {key}, id FROM {table}"))).all()  # noqa: S608
            out[table] = {str(row[0]): str(row[1]) for row in rows}
    return out


async def test_operator_reviewed_translation_committed_during_seed_is_not_overwritten(
    sessionmaker: Any,
) -> None:
    """A reviewed translation committed while the seed is in flight must survive it (D5).

    Lost-update check. Setup leaves the trade with no Hindi name, so the seed would
    fill it from the file. The operator then commits a reviewed value while the seed
    is in flight. The seed must keep the reviewed value.
    """
    await run_seed(sessionmaker, apply=True)
    await _execute(
        sessionmaker,
        "UPDATE trades SET name_hi = NULL, name_hi_review = 'missing' WHERE slug = :slug",
        {"slug": SEEDED_TRADE},
    )

    async with sessionmaker() as operator:
        await operator.execute(  # autobegins; the row stays locked until commit
            text(
                "UPDATE trades SET name_hi = 'OPERATOR-REVIEWED', name_hi_review = 'reviewed' "
                "WHERE slug = :slug"
            ),
            {"slug": SEEDED_TRADE},
        )
        seed = asyncio.create_task(run_seed(sessionmaker, apply=True))
        await asyncio.sleep(BLOCKED_FOR_SECONDS)
        assert not seed.done(), "the seed must wait for the in-flight operator edit"
        await operator.commit()
        await seed

    assert await _trade_translation(sessionmaker, SEEDED_TRADE) == (
        "OPERATOR-REVIEWED",
        "reviewed",
    )


async def test_operator_reviewed_translation_committed_during_import_is_not_overwritten(
    sessionmaker: Any, tmp_path: Path
) -> None:
    """The importer must not overwrite a reviewed translation committed mid-run (D2)."""
    directory = _copy_fixture(tmp_path / "locations")
    await run_import(sessionmaker, directory, apply=True, allow_synthetic=True)
    await _execute(
        sessionmaker,
        "UPDATE districts SET name_hi = NULL, name_hi_review = 'missing' WHERE lgd_code = :c",
        {"c": SYNTHETIC_DISTRICT_LGD},
    )

    async with sessionmaker() as operator:
        await operator.execute(
            text(
                "UPDATE districts SET name_hi = 'OPERATOR-REVIEWED', "
                "name_hi_review = 'reviewed' WHERE lgd_code = :c"
            ),
            {"c": SYNTHETIC_DISTRICT_LGD},
        )
        importer = asyncio.create_task(
            run_import(sessionmaker, directory, apply=True, allow_synthetic=True)
        )
        await asyncio.sleep(BLOCKED_FOR_SECONDS)
        assert not importer.done(), "the import must wait for the in-flight operator edit"
        await operator.commit()
        await importer

    assert await _district_translation(sessionmaker, SYNTHETIC_DISTRICT_LGD) == (
        "OPERATOR-REVIEWED",
        "reviewed",
    )


async def test_concurrent_seeds_create_each_identity_exactly_once(sessionmaker: Any) -> None:
    """Two seeds racing: one inserts everything, the other changes nothing."""
    first, second = await asyncio.gather(
        run_seed(sessionmaker, apply=True), run_seed(sessionmaker, apply=True)
    )
    inserted = first.counts("trades").inserted + second.counts("trades").inserted
    unchanged = first.counts("trades").unchanged + second.counts("trades").unchanged
    assert inserted == 15
    assert unchanged == 15
    assert await _scalar(sessionmaker, "SELECT count(*) FROM trades") == 15
    assert await _scalar(sessionmaker, "SELECT count(DISTINCT slug) FROM trades") == 15
    assert await _scalar(sessionmaker, "SELECT count(*) FROM employer_categories") == 10


async def test_concurrent_seed_and_import_leave_the_same_identities_on_rerun(
    sessionmaker: Any, tmp_path: Path
) -> None:
    """Seed and import in parallel, then a rerun: no UUID changes and no new rows."""
    directory = _copy_fixture(tmp_path / "locations")
    await asyncio.gather(
        run_seed(sessionmaker, apply=True),
        run_import(sessionmaker, directory, apply=True, allow_synthetic=True),
    )
    before = await _identities(sessionmaker)
    rerun_seed = await run_seed(sessionmaker, apply=True)
    rerun_import = await run_import(sessionmaker, directory, apply=True, allow_synthetic=True)
    assert await _identities(sessionmaker) == before
    assert not rerun_seed.changed
    assert not rerun_import.changed


async def test_a_writer_waits_for_the_reference_lock_holder(sessionmaker: Any) -> None:
    """The advisory lock is the serialisation point: a holder blocks every writer."""
    async with sessionmaker() as holder:
        await take_reference_lock(holder)  # autobegins; the lock lives until commit
        writer = asyncio.create_task(run_seed(sessionmaker, apply=True))
        await asyncio.sleep(BLOCKED_FOR_SECONDS)
        assert not writer.done(), "a writer must not run while the lock is held"
        assert await _scalar(sessionmaker, "SELECT count(*) FROM trades") == 0
        await holder.commit()
        report = await writer
    assert report.counts("trades").inserted == 15


async def test_a_rejected_import_beside_a_valid_import_writes_nothing(
    sessionmaker: Any, tmp_path: Path
) -> None:
    """A dataset that fails validation never reaches the database, even concurrently."""
    valid = _copy_fixture(tmp_path / "valid")
    invalid = _copy_fixture(tmp_path / "invalid")
    districts_csv = invalid / "districts.csv"
    districts_csv.write_text(
        districts_csv.read_text(encoding="utf-8") + "9999,99991,Orphan,,,\n", encoding="utf-8"
    )
    results = await asyncio.gather(
        run_import(sessionmaker, valid, apply=True, allow_synthetic=True),
        run_import(sessionmaker, invalid, apply=True, allow_synthetic=True),
        return_exceptions=True,
    )
    valid_result, invalid_result = results
    assert not isinstance(valid_result, BaseException), valid_result
    assert isinstance(invalid_result, OperatorRejectedError)
    assert await _scalar(sessionmaker, "SELECT count(*) FROM states") == 1
    assert await _scalar(sessionmaker, "SELECT count(*) FROM districts") == 2
    assert await _scalar(sessionmaker, "SELECT count(*) FROM blocks") == 3
    assert (
        await _scalar(sessionmaker, "SELECT count(*) FROM districts WHERE lgd_code = '99991'") == 0
    )


async def test_database_constraints_reject_a_duplicate_identity_outside_the_operator_path(
    sessionmaker: Any,
) -> None:
    """Defence in depth: even a writer that bypasses the lock cannot duplicate an identity."""
    await run_seed(sessionmaker, apply=True)
    with pytest.raises(IntegrityError) as excinfo:
        await _execute(
            sessionmaker,
            "INSERT INTO trades (id, slug, name_en, name_hi, name_hi_review, name_or, "
            "name_or_review, is_active, sort_order, created_at, updated_at) "
            "VALUES (:id, :slug, 'Duplicate', NULL, 'missing', NULL, 'missing', true, 0, "
            "now(), now())",
            {"id": uuid.uuid4(), "slug": SEEDED_TRADE},
        )
    assert "unique" in str(excinfo.value).lower() or "uq_" in str(excinfo.value)
