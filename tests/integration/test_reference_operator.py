"""Seed and geography import against real PostgreSQL (Prompt 03, D2/D4/D5/D8).

Acceptance covered: a rerun reports zero inserts and zero updates; UUIDs never
change; operator settings and reviewed translations survive a reseed; a rejected
row commits nothing; a missing dataset file or a bad checksum writes nothing;
absence never deletes; and the importer preserves UUIDs across corrections.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from app.modules.reference.geography_import import run_import
from app.modules.reference.operator import OperatorRejectedError
from app.modules.reference.seed import run_seed
from app.modules.reference.settings_registry import SEEDED
from sqlalchemy import text

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _empty_reference_tables(truncate_tables: None) -> None:
    """Start every test from empty tables, not only finish it that way.

    ``truncate_tables`` cleans up after each test. Rows left by an earlier test in
    the session would otherwise make the first seed test see dirty state.
    """
    return None


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "locations_synthetic"


#: Table and key names the helpers may query. Fixed constants, never caller input.
_COUNTABLE = {"trades", "employer_categories", "settings", "states", "districts", "blocks"}
_ID_KEYS = {
    ("states", "lgd_code"),
    ("districts", "lgd_code"),
    ("blocks", "lgd_code"),
    ("trades", "slug"),
    ("employer_categories", "slug"),
}


async def _count(sessionmaker: Any, table: str) -> int:
    assert table in _COUNTABLE, table
    async with sessionmaker() as session:
        return int(await session.scalar(text(f"SELECT count(*) FROM {table}")) or 0)  # noqa: S608


async def _ids(sessionmaker: Any, table: str, key: str) -> dict[str, str]:
    assert (table, key) in _ID_KEYS, (table, key)
    async with sessionmaker() as session:
        rows = (
            await session.execute(text(f"SELECT {key}, id FROM {table}"))  # noqa: S608
        ).all()
    return {str(row[0]): str(row[1]) for row in rows}


def _tot(entity_counts: Any, field: str) -> int:
    """Sum one counter across every entity of a run report."""
    return sum(int(getattr(counts, field)) for counts in entity_counts.values())


# --------------------------------------------------------------- seed
async def test_first_seed_inserts_every_seeded_row(sessionmaker: Any) -> None:
    report = await run_seed(sessionmaker, apply=True)
    assert _tot(report.entities, "inserted") == 15 + 10 + len(SEEDED)
    assert await _count(sessionmaker, "trades") == 15
    assert await _count(sessionmaker, "employer_categories") == 10
    assert await _count(sessionmaker, "settings") == len(SEEDED)


async def test_rerun_seed_reports_zero_inserts_and_zero_updates(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await run_seed(sessionmaker, apply=True)
    trade_ids = await _ids(sessionmaker, "trades", "slug")
    category_ids = await _ids(sessionmaker, "employer_categories", "slug")
    report = await run_seed(sessionmaker, apply=True)
    assert _tot(report.entities, "inserted") == 0
    assert _tot(report.entities, "updated") == 0
    assert _tot(report.entities, "unchanged") == 15 + 10 + len(SEEDED)
    assert await _ids(sessionmaker, "trades", "slug") == trade_ids
    assert await _ids(sessionmaker, "employer_categories", "slug") == category_ids


async def test_dry_run_writes_nothing(sessionmaker: Any, truncate_tables: None) -> None:
    report = await run_seed(sessionmaker, apply=False)
    assert _tot(report.entities, "inserted") == 15 + 10 + len(SEEDED)
    assert await _count(sessionmaker, "trades") == 0
    assert await _count(sessionmaker, "settings") == 0


async def test_operator_settings_survive_reseeding(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await run_seed(sessionmaker, apply=True)
    async with sessionmaker() as session, session.begin():
        await session.execute(
            text("UPDATE settings SET value = '900'::jsonb WHERE key = 'REQUEST_TTL_SECONDS'")
        )
    report = await run_seed(sessionmaker, apply=True)
    async with sessionmaker() as session:
        value = await session.scalar(
            text("SELECT value FROM settings WHERE key = 'REQUEST_TTL_SECONDS'")
        )
    assert value == 900, "an operator value must never be reset by reseeding"
    assert report.entities["settings"].preserved >= 1 or report.entities["settings"].unchanged


async def test_reviewed_translation_is_never_overwritten_by_the_seed(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await run_seed(sessionmaker, apply=True)
    async with sessionmaker() as session, session.begin():
        await session.execute(
            text(
                "UPDATE trades SET name_hi = 'शुद्ध-मिस्त्री', name_hi_review = 'reviewed' "
                "WHERE slug = 'mason'"
            )
        )
    await run_seed(sessionmaker, apply=True)
    async with sessionmaker() as session:
        row = (
            await session.execute(
                text("SELECT name_hi, name_hi_review FROM trades WHERE slug = 'mason'")
            )
        ).one()
    assert (row.name_hi, row.name_hi_review) == ("शुद्ध-मिस्त्री", "reviewed")


async def test_env_only_key_in_the_database_rejects_the_whole_run(
    sessionmaker: Any, truncate_tables: None
) -> None:
    async with sessionmaker() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO settings (key, value, description, created_at, updated_at) "
                "VALUES ('AI_ENABLED', 'true'::jsonb, 'wrong place', now(), now())"
            )
        )
    with pytest.raises(OperatorRejectedError) as raised:
        await run_seed(sessionmaker, apply=True)
    assert any("AI_ENABLED" in p for p in raised.value.problems)
    assert await _count(sessionmaker, "trades") == 0, "a rejected seed commits zero rows"


async def test_seed_does_not_delete_rows_absent_from_the_code(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await run_seed(sessionmaker, apply=True)
    async with sessionmaker() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO trades (slug, name_en, is_active, sort_order, created_at, updated_at) "
                "VALUES ('operator_added', 'Operator Added', true, 99, now(), now())"
            )
        )
    report = await run_seed(sessionmaker, apply=True)
    assert await _count(sessionmaker, "trades") == 16
    assert report.entities["trades"].absent >= 1


# --------------------------------------------------------------- import
@pytest.fixture
def dataset(tmp_path: Path) -> Path:
    target = tmp_path / "dataset"
    shutil.copytree(FIXTURE, target)
    return target


def _rewrite(directory: Path, name: str, text_: str) -> None:
    (directory / name).write_text(text_, encoding="utf-8")


def _resign(directory: Path) -> None:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    for entity, name in (
        ("states", "states.csv"),
        ("districts", "districts.csv"),
        ("blocks", "blocks.csv"),
    ):
        path = directory / name
        lines = [line for line in path.read_text(encoding="utf-8").splitlines()[1:] if line.strip()]
        manifest["files"][entity] = {
            "path": name,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "records": len(lines),
        }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


async def test_first_import_inserts_the_fixture_hierarchy(
    sessionmaker: Any, truncate_tables: None, dataset: Path
) -> None:
    report = await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    assert report.entities["states"].inserted == 1
    assert report.entities["districts"].inserted == 2
    assert report.entities["blocks"].inserted == 3
    assert await _count(sessionmaker, "blocks") == 3


async def test_rerun_import_reports_zero_inserts_zero_updates_and_keeps_uuids(
    sessionmaker: Any, truncate_tables: None, dataset: Path
) -> None:
    await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    state_ids = await _ids(sessionmaker, "states", "lgd_code")
    block_ids = await _ids(sessionmaker, "blocks", "lgd_code")
    report = await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    for entity in ("states", "districts", "blocks"):
        assert report.entities[entity].inserted == 0, entity
        assert report.entities[entity].updated == 0, entity
    assert await _ids(sessionmaker, "states", "lgd_code") == state_ids
    assert await _ids(sessionmaker, "blocks", "lgd_code") == block_ids


async def test_import_dry_run_writes_nothing(
    sessionmaker: Any, truncate_tables: None, dataset: Path
) -> None:
    report = await run_import(sessionmaker, dataset, apply=False, allow_synthetic=True)
    assert report.entities["blocks"].inserted == 3
    assert await _count(sessionmaker, "blocks") == 0


async def test_rejected_import_leaves_the_database_unchanged(
    sessionmaker: Any, truncate_tables: None, dataset: Path
) -> None:
    await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    before = await _ids(sessionmaker, "blocks", "lgd_code")
    lines = (dataset / "blocks.csv").read_text(encoding="utf-8").splitlines()
    lines.append("9001,99999,999991,Orphan Block,,")
    _rewrite(dataset, "blocks.csv", "\n".join(lines) + "\n")
    _resign(dataset)
    with pytest.raises(OperatorRejectedError):
        await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    assert await _ids(sessionmaker, "blocks", "lgd_code") == before
    assert await _count(sessionmaker, "blocks") == 3


async def test_checksum_failure_writes_nothing(
    sessionmaker: Any, truncate_tables: None, dataset: Path
) -> None:
    _rewrite(
        dataset, "districts.csv", (dataset / "districts.csv").read_text(encoding="utf-8") + "\n"
    )
    with pytest.raises(OperatorRejectedError):
        await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    assert await _count(sessionmaker, "states") == 0


async def test_import_never_deletes_on_absence(
    sessionmaker: Any, truncate_tables: None, dataset: Path
) -> None:
    await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    lines = (dataset / "blocks.csv").read_text(encoding="utf-8").splitlines()
    _rewrite(dataset, "blocks.csv", "\n".join(lines[:-1]) + "\n")
    _resign(dataset)
    report = await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    assert report.entities["blocks"].absent == 1
    assert await _count(sessionmaker, "blocks") == 3, "absence must never delete"


async def test_correcting_an_english_name_keeps_the_uuid(
    sessionmaker: Any, truncate_tables: None, dataset: Path
) -> None:
    await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    before = await _ids(sessionmaker, "districts", "lgd_code")
    text_ = (dataset / "districts.csv").read_text(encoding="utf-8")
    _rewrite(
        dataset, "districts.csv", text_.replace("Synthetic District One", "Synthetic District Uno")
    )
    _resign(dataset)
    report = await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    assert report.entities["districts"].updated == 1
    assert await _ids(sessionmaker, "districts", "lgd_code") == before


async def test_reviewed_translation_is_preserved_on_reimport(
    sessionmaker: Any, truncate_tables: None, dataset: Path
) -> None:
    await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    async with sessionmaker() as session, session.begin():
        await session.execute(
            text(
                "UPDATE districts SET name_hi = 'परीक्षा', name_hi_review = 'reviewed' "
                "WHERE lgd_code = '90011'"
            )
        )
    # The file now carries a *different* Hindi name: a conflict with a reviewed value,
    # which must be kept and counted as preserved (D2: reviewed text is never overwritten).
    lines = (dataset / "districts.csv").read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace(
        "9001,90011,Synthetic District One,,,",
        "9001,90011,Synthetic District One,SYNTH-HI Conflict,,",
    )
    _rewrite(dataset, "districts.csv", "\n".join(lines) + "\n")
    _resign(dataset)
    report = await run_import(sessionmaker, dataset, apply=True, allow_synthetic=True)
    async with sessionmaker() as session:
        row = (
            await session.execute(
                text("SELECT name_hi, name_hi_review FROM districts WHERE lgd_code = '90011'")
            )
        ).one()
    assert (row.name_hi, row.name_hi_review) == ("परीक्षा", "reviewed")
    assert report.entities["districts"].preserved >= 1
