"""Idempotent seed of trades, employer categories and default settings (D4, D5, D8).

Rules, enforced in code and covered by tests:

* A rerun reports zero inserts and zero updates, and UUIDs never change.
* Missing rows are inserted. A missing translation is filled, and a filled
  translation is ``unreviewed`` (never ``reviewed``).
* Operator or reviewed values are never overwritten. A difference is counted as
  ``preserved``.
* Nothing is deleted. A database row absent from the seed is counted as ``absent``.
* Settings: a missing key is inserted with its registry default. An existing key
  keeps its value. An env-only key found in the table rejects the whole run.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from sqlalchemy import insert, select, update

from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.reference import (
    REVIEW_MISSING,
    REVIEW_UNREVIEWED,
    EmployerCategory,
    Setting,
    Trade,
)
from app.modules.reference.operator import (
    EntityCounts,
    OperatorRejectedError,
    RunReport,
    take_reference_lock,
)
from app.modules.reference.settings_registry import (
    ENV_ONLY_KEYS,
    SEEDED,
    SettingDef,
    SettingValidationError,
    validate_value,
)

DATA_DIR: Final[Path] = Path(__file__).resolve().parents[2] / "db" / "seeds" / "data"
_SLUG: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{1,79}$")
_MAX_NAME: Final[int] = 120

Catalogue = type[Trade] | type[EmployerCategory]


@dataclass(frozen=True, slots=True)
class CatalogueRecord:
    slug: str
    name_en: str
    name_hi: str | None
    name_or: str | None
    sort_order: int


def load_catalogue(filename: str) -> list[CatalogueRecord]:
    """Parse and validate one seed file. Raises :class:`OperatorRejectedError` on any problem."""
    path = DATA_DIR / filename
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OperatorRejectedError([f"{filename}: unreadable ({type(exc).__name__})"]) from exc
    problems: list[str] = []
    records: list[CatalogueRecord] = []
    seen: set[str] = set()
    for index, raw in enumerate(document.get("records", [])):
        where = f"{filename}[{index}]"
        slug = raw.get("slug")
        if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
            problems.append(f"{where}: slug must match {_SLUG.pattern}")
            continue
        if slug in seen:
            problems.append(f"{where}: duplicate slug {slug!r}")
        seen.add(slug)
        name_en = raw.get("name_en")
        if not isinstance(name_en, str) or not name_en.strip() or len(name_en) > _MAX_NAME:
            problems.append(f"{where}: name_en is required (<= {_MAX_NAME} characters)")
            continue
        translations: dict[str, str | None] = {}
        for lang in ("name_hi", "name_or"):
            value = raw.get(lang)
            if value is not None and (
                not isinstance(value, str) or not value.strip() or len(value) > _MAX_NAME
            ):
                problems.append(f"{where}: {lang} must be null or a non-empty string")
            translations[lang] = value
        sort_order = raw.get("sort_order")
        if type(sort_order) is not int:
            problems.append(f"{where}: sort_order must be an integer")
            continue
        records.append(
            CatalogueRecord(
                slug=slug,
                name_en=name_en,
                name_hi=translations["name_hi"],
                name_or=translations["name_or"],
                sort_order=sort_order,
            )
        )
    if problems:
        raise OperatorRejectedError(problems)
    return records


def load_trades() -> list[CatalogueRecord]:
    return load_catalogue("trades.json")


def load_employer_categories() -> list[CatalogueRecord]:
    return load_catalogue("employer_categories.json")


def _review_for(value: str | None) -> str:
    return REVIEW_UNREVIEWED if value is not None else REVIEW_MISSING


async def _seed_catalogue(
    session: TransactionSession,
    model: Catalogue,
    records: list[CatalogueRecord],
    *,
    apply: bool,
    counts: EntityCounts,
) -> None:
    wanted = {record.slug for record in records}
    # FOR UPDATE: a translation committed by an operator (who does not take the advisory
    # lock) after this read must not be overwritten by a stale plan. The row lock makes
    # the read wait for that commit and then see the committed value.
    existing = {
        row.slug: row for row in (await session.execute(select(model).with_for_update())).scalars()
    }
    counts.absent += len(existing.keys() - wanted)
    for record in records:
        row = existing.get(record.slug)
        if row is None:
            counts.inserted += 1
            if apply:
                await session.execute(
                    insert(model).values(
                        id=uuid.uuid4(),
                        slug=record.slug,
                        name_en=record.name_en,
                        name_hi=record.name_hi,
                        name_hi_review=_review_for(record.name_hi),
                        name_or=record.name_or,
                        name_or_review=_review_for(record.name_or),
                        is_active=True,
                        sort_order=record.sort_order,
                    )
                )
            continue

        changes: dict[str, str] = {}
        kept = row.name_en != record.name_en  # operator-owned name: never overwritten
        for lang, seed_value in (("hi", record.name_hi), ("or", record.name_or)):
            db_value = getattr(row, f"name_{lang}")
            if seed_value is None or db_value == seed_value:
                continue
            if db_value is None:
                changes[f"name_{lang}"] = seed_value
                changes[f"name_{lang}_review"] = REVIEW_UNREVIEWED
            else:
                kept = True  # reviewed or operator text is never overwritten
        if row.sort_order != record.sort_order or not row.is_active:
            kept = True  # operator reordering or deactivation is kept

        if changes:
            counts.updated += 1
            if apply:
                await session.execute(update(model).where(model.id == row.id).values(**changes))
        elif kept:
            counts.preserved += 1
        else:
            counts.unchanged += 1


def settings_env_only_problems(stored_keys: set[str]) -> list[str]:
    """Env-only keys must never sit in the database (D4). Each one rejects the run."""
    return [
        f"env-only key {key!r} must not be stored in settings; delete that row manually"
        for key in sorted(stored_keys & ENV_ONLY_KEYS)
    ]


async def _seed_settings(session: TransactionSession, *, apply: bool, report: RunReport) -> None:
    counts = report.counts("settings")
    existing = {row.key: row for row in (await session.execute(select(Setting))).scalars()}
    registry_keys = {definition.key for definition in SEEDED}
    counts.absent += len(existing.keys() - registry_keys)
    for key in sorted(existing.keys() - registry_keys):
        report.warnings.append(f"settings key {key!r} is not in the registry (kept, not deleted)")
    for definition in SEEDED:
        row = existing.get(definition.key)
        if row is None:
            counts.inserted += 1
            if apply:
                await session.execute(
                    insert(Setting).values(
                        id=uuid.uuid4(),
                        key=definition.key,
                        value=definition.default,
                        description=definition.description,
                        updated_by=None,
                    )
                )
            continue
        _warn_if_operator_value_is_outside_registry(definition, row.value, report)
        if row.description != definition.description:
            # Description is documentation owned by code. The value is never touched.
            counts.updated += 1
            if apply:
                await session.execute(
                    update(Setting)
                    .where(Setting.id == row.id)
                    .values(description=definition.description)
                )
        elif row.value == definition.default:
            counts.unchanged += 1
        else:
            counts.preserved += 1


def _warn_if_operator_value_is_outside_registry(
    definition: SettingDef, stored: object, report: RunReport
) -> None:
    try:
        validate_value(definition, stored)
    except SettingValidationError as exc:
        report.warnings.append(
            f"operator value for {definition.key} is outside the registry rules and was kept: {exc}"
        )


async def run_seed(sessionmaker: object, *, apply: bool = True) -> RunReport:
    """Seed trades, employer categories and settings in one transaction.

    ``apply=False`` plans the run and writes nothing. Problems are detected before
    any write, and any exception rolls the whole run back.
    """
    trades = load_trades()
    categories = load_employer_categories()
    report = RunReport(dry_run=not apply)
    async with UnitOfWork(sessionmaker) as uow:  # type: ignore[arg-type]
        session = uow.session
        await take_reference_lock(session)
        stored_keys = {row.key for row in (await session.execute(select(Setting))).scalars()}
        problems = settings_env_only_problems(stored_keys)
        if problems:
            raise OperatorRejectedError(problems)
        await _seed_catalogue(session, Trade, trades, apply=apply, counts=report.counts("trades"))
        await _seed_catalogue(
            session,
            EmployerCategory,
            categories,
            apply=apply,
            counts=report.counts("employer_categories"),
        )
        await _seed_settings(session, apply=apply, report=report)
    return report


__all__ = [
    "CatalogueRecord",
    "load_catalogue",
    "load_employer_categories",
    "load_trades",
    "run_seed",
]
