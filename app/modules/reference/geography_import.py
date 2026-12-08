"""Geography importer: states, districts and blocks from a verified LGD dataset (D2).

The dataset is a directory holding ``manifest.json`` and three CSV files. The
contract is documented in ``docs/DATA_IMPORT.md``. In short:

* LGD (Local Government Directory) codes are canonical identities. Census 2011
  codes are optional and stored in their own column. They never identify a row.
* The manifest records the source, version or retrieval date, the identifier
  system, a SHA-256 checksum and a record count for every file. Each one is
  verified before parsing.
* The whole dataset is validated before the first write. Any rejected row
  rejects the run, so nothing is written and the exit status is non-zero.
* Matching is by LGD code first. A natural-key fallback (state code; district
  name within state; block name within district) is used only when it finds
  exactly one row with no conflicting external identity.
* UUIDs are preserved. Names may be corrected for a row matched by LGD code.
  A reviewed translation is never overwritten. Parents are never moved.
* Absence from a file never deletes or deactivates a row.
* A synthetic dataset (``"synthetic": true``) is refused unless the caller sets
  ``allow_synthetic``. Tests use it. Production geography must never come from it.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from sqlalchemy import insert, select, update

from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.reference import (
    REVIEW_MISSING,
    REVIEW_REVIEWED,
    REVIEW_UNREVIEWED,
    Block,
    District,
    State,
)
from app.modules.reference.operator import (
    EntityCounts,
    OperatorRejectedError,
    RunReport,
    take_reference_lock,
)

MANIFEST_NAME: Final[str] = "manifest.json"
MANIFEST_VERSION: Final[int] = 1
IDENTIFIER_SYSTEM: Final[str] = "LGD"
ENTITY_TYPES: Final[tuple[str, ...]] = ("states", "districts", "blocks")
COLUMNS: Final[dict[str, tuple[str, ...]]] = {
    "states": (
        "lgd_state_code",
        "state_code",
        "name_en",
        "name_hi",
        "name_or",
        "census_2011_state_code",
    ),
    "districts": (
        "lgd_state_code",
        "lgd_district_code",
        "name_en",
        "name_hi",
        "name_or",
        "census_2011_district_code",
    ),
    "blocks": (
        "lgd_state_code",
        "lgd_district_code",
        "lgd_block_code",
        "name_en",
        "name_hi",
        "name_or",
    ),
}
REQUIRED_COLUMNS: Final[dict[str, frozenset[str]]] = {
    "states": frozenset({"lgd_state_code", "state_code", "name_en"}),
    "districts": frozenset({"lgd_state_code", "lgd_district_code", "name_en"}),
    "blocks": frozenset({"lgd_state_code", "lgd_district_code", "lgd_block_code", "name_en"}),
}
_DIGITS: Final[re.Pattern[str]] = re.compile(r"^[0-9]{1,16}$")
_STATE_CODE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{2,4}$")
_SHA256: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_DATE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATASET_ID: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
_MAX_NAME: Final[int] = 120
_LANGS: Final[tuple[str, ...]] = ("hi", "or")


@dataclass(frozen=True, slots=True)
class FileSpec:
    name: str
    sha256: str
    records: int


@dataclass(frozen=True, slots=True)
class Manifest:
    dataset_id: str
    synthetic: bool
    source_name: str
    source_url: str | None
    source_version: str | None
    retrieved_on: str | None
    files: dict[str, FileSpec]


@dataclass(frozen=True, slots=True)
class StateRow:
    lgd_code: str
    state_code: str
    name_en: str
    name_hi: str | None
    name_or: str | None
    census_code: str | None
    line: int


@dataclass(frozen=True, slots=True)
class DistrictRow:
    lgd_state_code: str
    lgd_code: str
    name_en: str
    name_hi: str | None
    name_or: str | None
    census_code: str | None
    line: int


@dataclass(frozen=True, slots=True)
class BlockRow:
    lgd_state_code: str
    lgd_district_code: str
    lgd_code: str
    name_en: str
    name_hi: str | None
    name_or: str | None
    line: int


@dataclass(slots=True)
class Dataset:
    manifest: Manifest
    states: list[StateRow] = field(default_factory=list)
    districts: list[DistrictRow] = field(default_factory=list)
    blocks: list[BlockRow] = field(default_factory=list)


# --------------------------------------------------------------------- manifest
def load_manifest(directory: Path) -> Manifest:
    """Read and structurally validate ``manifest.json``. Raises on any problem."""
    path = directory / MANIFEST_NAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OperatorRejectedError(
            [f"{MANIFEST_NAME}: unreadable ({type(exc).__name__})"]
        ) from exc
    problems: list[str] = []
    if not isinstance(raw, dict):
        raise OperatorRejectedError([f"{MANIFEST_NAME}: must be a JSON object"])
    if raw.get("manifest_version") != MANIFEST_VERSION:
        problems.append(f"manifest_version must be {MANIFEST_VERSION}")
    dataset_id = raw.get("dataset_id")
    if not isinstance(dataset_id, str) or not _DATASET_ID.fullmatch(dataset_id):
        problems.append("dataset_id must be lowercase letters, digits and hyphens (3-64)")
    if raw.get("identifier_system") != IDENTIFIER_SYSTEM:
        problems.append(f"identifier_system must be {IDENTIFIER_SYSTEM!r}")
    synthetic = raw.get("synthetic")
    if type(synthetic) is not bool:
        problems.append("synthetic must be true or false")
    source = raw.get("source")
    source_name = source_url = source_version = retrieved_on = None
    if not isinstance(source, dict):
        problems.append("source must be an object")
    else:
        source_name = source.get("name")
        source_url = source.get("url")
        source_version = source.get("version")
        retrieved_on = source.get("retrieved_on")
        if not isinstance(source_name, str) or not source_name.strip():
            problems.append("source.name is required")
        if source_version is None and retrieved_on is None:
            problems.append("source.version or source.retrieved_on is required")
        if retrieved_on is not None and (
            not isinstance(retrieved_on, str) or not _DATE.fullmatch(retrieved_on)
        ):
            problems.append("source.retrieved_on must be YYYY-MM-DD")
    files_raw = raw.get("files")
    files: dict[str, FileSpec] = {}
    if not isinstance(files_raw, dict) or set(files_raw) != set(ENTITY_TYPES):
        problems.append(f"files must describe exactly {list(ENTITY_TYPES)}")
    else:
        for entity in ENTITY_TYPES:
            spec = files_raw[entity]
            name = spec.get("path") if isinstance(spec, dict) else None
            digest = spec.get("sha256") if isinstance(spec, dict) else None
            records = spec.get("records") if isinstance(spec, dict) else None
            if not isinstance(name, str) or not name or "/" in name or ".." in name:
                problems.append(f"files.{entity}.path must be a bare file name")
                continue
            if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                problems.append(f"files.{entity}.sha256 must be 64 lowercase hex characters")
                continue
            if type(records) is not int or records < 0:
                problems.append(f"files.{entity}.records must be a non-negative integer")
                continue
            files[entity] = FileSpec(name=name, sha256=digest, records=records)
    if problems:
        raise OperatorRejectedError([f"{MANIFEST_NAME}: {p}" for p in problems])
    assert isinstance(dataset_id, str) and isinstance(source_name, str)
    return Manifest(
        dataset_id=dataset_id,
        synthetic=bool(synthetic),
        source_name=source_name,
        source_url=source_url if isinstance(source_url, str) else None,
        source_version=source_version if isinstance(source_version, str) else None,
        retrieved_on=retrieved_on if isinstance(retrieved_on, str) else None,
        files=files,
    )


# ----------------------------------------------------------------------- parsing
def _clean(value: str | None) -> str:
    """NFC-normalise, strip and reject control characters. Empty stays empty."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFC", value).strip()
    if any(unicodedata.category(ch) == "Cc" for ch in text):
        raise ValueError("control characters are not allowed")
    return text


def _optional_name(value: str, where: str, problems: list[str]) -> str | None:
    if not value:
        return None
    if len(value) > _MAX_NAME:
        problems.append(f"{where}: name longer than {_MAX_NAME} characters")
    return value


def _read_csv(path: Path, entity: str, problems: list[str]) -> list[dict[str, str]]:
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"{path.name}: unreadable as UTF-8 ({type(exc).__name__})")
        return []
    reader = csv.DictReader(io.StringIO(text, newline=""))
    header = reader.fieldnames or []
    expected = set(COLUMNS[entity])
    if len(header) != len(set(header)) or set(header) != expected:
        problems.append(
            f"{path.name}: header must be exactly {', '.join(COLUMNS[entity])}"
            f" (got {', '.join(header) or 'nothing'})"
        )
        return []
    rows: list[dict[str, str]] = []
    for row in reader:
        line = reader.line_num
        if None in row:
            problems.append(f"{path.name}:{line}: too many fields")
            continue
        if any(value is None for value in row.values()):
            problems.append(f"{path.name}:{line}: too few fields")
            continue
        try:
            cleaned = {key: _clean(value) for key, value in row.items()}
        except ValueError as exc:
            problems.append(f"{path.name}:{line}: {exc}")
            continue
        missing = sorted(key for key in REQUIRED_COLUMNS[entity] if not cleaned[key])
        if missing:
            problems.append(f"{path.name}:{line}: required value missing: {', '.join(missing)}")
            continue
        cleaned["__line__"] = str(line)
        rows.append(cleaned)
    return rows


def _check_digits(value: str, label: str, where: str, problems: list[str]) -> None:
    if not _DIGITS.fullmatch(value):
        problems.append(f"{where}: {label} must be 1-16 digits")


def _parse_states(rows: list[dict[str, str]], file: str, problems: list[str]) -> list[StateRow]:
    parsed: list[StateRow] = []
    for raw in rows:
        where = f"{file}:{raw['__line__']}"
        _check_digits(raw["lgd_state_code"], "lgd_state_code", where, problems)
        if not _STATE_CODE.fullmatch(raw["state_code"]):
            problems.append(f"{where}: state_code must be 2-4 capital letters A-Z")
        census = raw["census_2011_state_code"] or None
        if census is not None:
            _check_digits(census, "census_2011_state_code", where, problems)
        parsed.append(
            StateRow(
                lgd_code=raw["lgd_state_code"],
                state_code=raw["state_code"],
                name_en=raw["name_en"],
                name_hi=_optional_name(raw["name_hi"], where, problems),
                name_or=_optional_name(raw["name_or"], where, problems),
                census_code=census,
                line=int(raw["__line__"]),
            )
        )
    return parsed


def _parse_districts(
    rows: list[dict[str, str]], file: str, problems: list[str]
) -> list[DistrictRow]:
    parsed: list[DistrictRow] = []
    for raw in rows:
        where = f"{file}:{raw['__line__']}"
        _check_digits(raw["lgd_state_code"], "lgd_state_code", where, problems)
        _check_digits(raw["lgd_district_code"], "lgd_district_code", where, problems)
        census = raw["census_2011_district_code"] or None
        if census is not None:
            _check_digits(census, "census_2011_district_code", where, problems)
        parsed.append(
            DistrictRow(
                lgd_state_code=raw["lgd_state_code"],
                lgd_code=raw["lgd_district_code"],
                name_en=raw["name_en"],
                name_hi=_optional_name(raw["name_hi"], where, problems),
                name_or=_optional_name(raw["name_or"], where, problems),
                census_code=census,
                line=int(raw["__line__"]),
            )
        )
    return parsed


def _parse_blocks(rows: list[dict[str, str]], file: str, problems: list[str]) -> list[BlockRow]:
    parsed: list[BlockRow] = []
    for raw in rows:
        where = f"{file}:{raw['__line__']}"
        for label in ("lgd_state_code", "lgd_district_code", "lgd_block_code"):
            _check_digits(raw[label], label, where, problems)
        parsed.append(
            BlockRow(
                lgd_state_code=raw["lgd_state_code"],
                lgd_district_code=raw["lgd_district_code"],
                lgd_code=raw["lgd_block_code"],
                name_en=raw["name_en"],
                name_hi=_optional_name(raw["name_hi"], where, problems),
                name_or=_optional_name(raw["name_or"], where, problems),
                line=int(raw["__line__"]),
            )
        )
    return parsed


def _verify_file(directory: Path, entity: str, spec: FileSpec, problems: list[str]) -> bool:
    path = directory / spec.name
    if not path.is_file():
        problems.append(f"{spec.name}: file listed in the manifest is missing")
        return False
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != spec.sha256:
        problems.append(f"{spec.name}: sha256 does not match the manifest")
        return False
    return True


def load_dataset(directory: Path, *, allow_synthetic: bool = False) -> Dataset:
    """Verify, parse and validate the whole dataset. Nothing is written here."""
    manifest = load_manifest(directory)
    problems: list[str] = []
    if manifest.synthetic and not allow_synthetic:
        raise OperatorRejectedError(
            [
                "synthetic dataset refused: it is for tests only. Production geography must "
                "come from a verified LGD export."
            ]
        )
    dataset = Dataset(manifest=manifest)
    for entity in ENTITY_TYPES:
        spec = manifest.files[entity]
        if not _verify_file(directory, entity, spec, problems):
            continue
        rows = _read_csv(directory / spec.name, entity, problems)
        if len(rows) != spec.records:
            problems.append(
                f"{spec.name}: manifest records={spec.records} but the file has {len(rows)} rows"
            )
        if entity == "states":
            dataset.states = _parse_states(rows, spec.name, problems)
        elif entity == "districts":
            dataset.districts = _parse_districts(rows, spec.name, problems)
        else:
            dataset.blocks = _parse_blocks(rows, spec.name, problems)
    problems.extend(_check_consistency(dataset))
    if problems:
        raise OperatorRejectedError(problems)
    return dataset


def _check_consistency(dataset: Dataset) -> list[str]:
    """Duplicates, unknown parents and inconsistent parents, all within the file set."""
    problems: list[str] = []
    state_by_lgd: dict[str, StateRow] = {}
    seen_codes: set[str] = set()
    seen_census: set[str] = set()
    for state in dataset.states:
        where = f"states.csv:{state.line}"
        if state.lgd_code in state_by_lgd:
            problems.append(f"{where}: duplicate lgd_state_code {state.lgd_code}")
        state_by_lgd[state.lgd_code] = state
        if state.state_code in seen_codes:
            problems.append(f"{where}: duplicate state_code {state.state_code}")
        seen_codes.add(state.state_code)
        if state.census_code is not None:
            if state.census_code in seen_census:
                problems.append(f"{where}: duplicate census_2011_state_code {state.census_code}")
            seen_census.add(state.census_code)

    district_by_lgd: dict[str, DistrictRow] = {}
    seen_census = set()
    names_in_state: set[tuple[str, str]] = set()
    for district in dataset.districts:
        where = f"districts.csv:{district.line}"
        if district.lgd_code in district_by_lgd:
            problems.append(f"{where}: duplicate lgd_district_code {district.lgd_code}")
        district_by_lgd[district.lgd_code] = district
        if district.lgd_state_code not in state_by_lgd:
            problems.append(
                f"{where}: lgd_state_code {district.lgd_state_code} is not in states.csv"
            )
        key = (district.lgd_state_code, district.name_en.casefold())
        if key in names_in_state:
            problems.append(f"{where}: district name {district.name_en!r} repeated in this state")
        names_in_state.add(key)
        if district.census_code is not None:
            if district.census_code in seen_census:
                problems.append(
                    f"{where}: duplicate census_2011_district_code {district.census_code}"
                )
            seen_census.add(district.census_code)

    block_codes: set[str] = set()
    names_in_district: set[tuple[str, str]] = set()
    for block in dataset.blocks:
        where = f"blocks.csv:{block.line}"
        if block.lgd_code in block_codes:
            problems.append(f"{where}: duplicate lgd_block_code {block.lgd_code}")
        block_codes.add(block.lgd_code)
        parent = district_by_lgd.get(block.lgd_district_code)
        if parent is None:
            problems.append(
                f"{where}: lgd_district_code {block.lgd_district_code} is not in districts.csv"
            )
        elif parent.lgd_state_code != block.lgd_state_code:
            problems.append(
                f"{where}: block claims state {block.lgd_state_code} but its district "
                f"{block.lgd_district_code} belongs to state {parent.lgd_state_code}"
            )
        key = (block.lgd_district_code, block.name_en.casefold())
        if key in names_in_district:
            problems.append(f"{where}: block name {block.name_en!r} repeated in this district")
        names_in_district.add(key)
    return problems


# ---------------------------------------------------------------------- planning
@dataclass(slots=True)
class Change:
    """One planned write. ``kind`` is ``insert``, ``update`` or ``unchanged``."""

    kind: str
    entity: str
    row_id: uuid.UUID
    values: dict[str, Any] = field(default_factory=dict)
    preserved: bool = False


def _translation_values(
    lang: str, db_value: str | None, db_review: str, file_value: str | None
) -> tuple[dict[str, Any], bool]:
    """Return (column updates, preserved) for one translation. Reviewed text is kept."""
    if file_value is None:
        return {}, False
    if db_value == file_value:
        return {}, False
    if db_value is None:
        return {f"name_{lang}": file_value, f"name_{lang}_review": REVIEW_UNREVIEWED}, False
    if db_review == REVIEW_REVIEWED:
        return {}, True
    return {f"name_{lang}": file_value, f"name_{lang}_review": REVIEW_UNREVIEWED}, False


def _localised_values(row: Any, file_row: Any) -> tuple[dict[str, Any], bool]:
    values: dict[str, Any] = {}
    preserved = False
    for lang, file_value in (("hi", file_row.name_hi), ("or", file_row.name_or)):
        changes, kept = _translation_values(
            lang, getattr(row, f"name_{lang}"), getattr(row, f"name_{lang}_review"), file_value
        )
        values.update(changes)
        preserved = preserved or kept
    return values, preserved


def _changes_for_matched(
    kind_label: str, entity: str, row: Any, file_row: Any, fields: dict[str, Any]
) -> Change:
    """Compare a matched row with its file row. ``fields`` are the non-translation columns."""
    values: dict[str, Any] = {}
    for column, file_value in fields.items():
        if file_value is None:
            continue
        current = getattr(row, column)
        if current is None:
            values[column] = file_value  # adopt an unset external code
        elif current != file_value:
            raise OperatorRejectedError(
                [f"{kind_label} line {file_row.line}: conflicts with the stored {column}"]
            )
    translation, preserved = _localised_values(row, file_row)
    values.update(translation)
    if file_row.name_en != row.name_en:
        values["name_en"] = file_row.name_en  # correction for an identity-matched row
    if not values:
        return Change("unchanged", entity, row.id, {}, preserved)
    return Change("update", entity, row.id, values, preserved)


@dataclass(slots=True)
class Plan:
    changes: list[Change] = field(default_factory=list)
    state_ids: dict[str, uuid.UUID] = field(default_factory=dict)
    district_ids: dict[str, uuid.UUID] = field(default_factory=dict)
    matched: dict[str, set[uuid.UUID]] = field(default_factory=dict)


def _plan_states(dataset: Dataset, existing: list[State], plan: Plan) -> None:
    by_lgd = {row.lgd_code: row for row in existing if row.lgd_code is not None}
    by_code = {row.code: row for row in existing}
    census_taken = {row.census_2011_code: row.id for row in existing if row.census_2011_code}
    for file_row in dataset.states:
        via_lgd = by_lgd.get(file_row.lgd_code)
        via_code = by_code.get(file_row.state_code)
        label = f"states.csv line {file_row.line}"
        if via_lgd is not None and via_code is not None and via_lgd.id != via_code.id:
            raise OperatorRejectedError(
                [f"{label}: state_code {file_row.state_code} belongs to a different LGD state"]
            )
        row = via_lgd or via_code
        if row is None:
            if file_row.census_code and file_row.census_code in census_taken:
                raise OperatorRejectedError(
                    [f"{label}: census_2011_state_code is already used by another state"]
                )
            new_id = uuid.uuid4()
            plan.state_ids[file_row.lgd_code] = new_id
            plan.changes.append(
                Change(
                    "insert",
                    "states",
                    new_id,
                    {
                        "code": file_row.state_code,
                        "lgd_code": file_row.lgd_code,
                        "census_2011_code": file_row.census_code,
                        "name_en": file_row.name_en,
                        "name_hi": file_row.name_hi,
                        "name_hi_review": _review(file_row.name_hi),
                        "name_or": file_row.name_or,
                        "name_or_review": _review(file_row.name_or),
                    },
                )
            )
            continue
        if row.lgd_code is not None and row.lgd_code != file_row.lgd_code:
            raise OperatorRejectedError(
                [f"{label}: state_code matches a row with another LGD code"]
            )
        if row.code != file_row.state_code:
            raise OperatorRejectedError(
                [f"{label}: matched LGD state has a different stored state_code"]
            )
        if file_row.census_code and row.census_2011_code not in (None, file_row.census_code):
            raise OperatorRejectedError([f"{label}: census_2011_state_code conflicts with storage"])
        if (
            file_row.census_code
            and row.census_2011_code is None
            and file_row.census_code in census_taken
        ):
            raise OperatorRejectedError([f"{label}: census_2011_state_code is already used"])
        plan.state_ids[file_row.lgd_code] = row.id
        plan.matched.setdefault("states", set()).add(row.id)
        plan.changes.append(
            _changes_for_matched(
                label,
                "states",
                row,
                file_row,
                {
                    "lgd_code": file_row.lgd_code,
                    "census_2011_code": file_row.census_code,
                },
            )
        )


def _review(value: str | None) -> str:
    return REVIEW_UNREVIEWED if value is not None else REVIEW_MISSING


def _plan_districts(dataset: Dataset, existing: list[District], plan: Plan) -> None:
    by_lgd = {row.lgd_code: row for row in existing if row.lgd_code is not None}
    by_name = {(row.state_id, row.name_en.casefold()): row for row in existing}
    census_taken = {row.census_2011_code: row.id for row in existing if row.census_2011_code}
    for file_row in dataset.districts:
        label = f"districts.csv line {file_row.line}"
        parent_id = plan.state_ids[file_row.lgd_state_code]
        via_lgd = by_lgd.get(file_row.lgd_code)
        via_name = by_name.get((parent_id, file_row.name_en.casefold()))
        if via_lgd is not None and via_name is not None and via_lgd.id != via_name.id:
            raise OperatorRejectedError(
                [f"{label}: district name already belongs to a different LGD district"]
            )
        row = via_lgd or via_name
        if row is None:
            if file_row.census_code and file_row.census_code in census_taken:
                raise OperatorRejectedError(
                    [f"{label}: census_2011_district_code is already used by another district"]
                )
            new_id = uuid.uuid4()
            plan.district_ids[file_row.lgd_code] = new_id
            plan.changes.append(
                Change(
                    "insert",
                    "districts",
                    new_id,
                    {
                        "state_id": parent_id,
                        "lgd_code": file_row.lgd_code,
                        "census_2011_code": file_row.census_code,
                        "name_en": file_row.name_en,
                        "name_hi": file_row.name_hi,
                        "name_hi_review": _review(file_row.name_hi),
                        "name_or": file_row.name_or,
                        "name_or_review": _review(file_row.name_or),
                    },
                )
            )
            continue
        if row.state_id != parent_id:
            raise OperatorRejectedError(
                [f"{label}: stored district belongs to a different state; parents are never moved"]
            )
        if row.lgd_code is not None and row.lgd_code != file_row.lgd_code:
            raise OperatorRejectedError(
                [f"{label}: district name matches a row with another LGD code"]
            )
        if file_row.census_code and row.census_2011_code not in (None, file_row.census_code):
            raise OperatorRejectedError(
                [f"{label}: census_2011_district_code conflicts with storage"]
            )
        plan.district_ids[file_row.lgd_code] = row.id
        plan.matched.setdefault("districts", set()).add(row.id)
        plan.changes.append(
            _changes_for_matched(
                label,
                "districts",
                row,
                file_row,
                {"lgd_code": file_row.lgd_code, "census_2011_code": file_row.census_code},
            )
        )


def _plan_blocks(dataset: Dataset, existing: list[Block], plan: Plan) -> None:
    by_lgd = {row.lgd_code: row for row in existing if row.lgd_code is not None}
    by_name = {(row.district_id, row.name_en.casefold()): row for row in existing}
    for file_row in dataset.blocks:
        label = f"blocks.csv line {file_row.line}"
        parent_id = plan.district_ids[file_row.lgd_district_code]
        via_lgd = by_lgd.get(file_row.lgd_code)
        via_name = by_name.get((parent_id, file_row.name_en.casefold()))
        if via_lgd is not None and via_name is not None and via_lgd.id != via_name.id:
            raise OperatorRejectedError(
                [f"{label}: block name already belongs to a different LGD block"]
            )
        row = via_lgd or via_name
        if row is None:
            new_id = uuid.uuid4()
            plan.changes.append(
                Change(
                    "insert",
                    "blocks",
                    new_id,
                    {
                        "district_id": parent_id,
                        "lgd_code": file_row.lgd_code,
                        "name_en": file_row.name_en,
                        "name_hi": file_row.name_hi,
                        "name_hi_review": _review(file_row.name_hi),
                        "name_or": file_row.name_or,
                        "name_or_review": _review(file_row.name_or),
                    },
                )
            )
            continue
        if row.district_id != parent_id:
            raise OperatorRejectedError(
                [f"{label}: stored block belongs to a different district; parents are never moved"]
            )
        if row.lgd_code is not None and row.lgd_code != file_row.lgd_code:
            raise OperatorRejectedError(
                [f"{label}: block name matches a row with another LGD code"]
            )
        plan.matched.setdefault("blocks", set()).add(row.id)
        plan.changes.append(
            _changes_for_matched(label, "blocks", row, file_row, {"lgd_code": file_row.lgd_code})
        )


def _check_final_names(districts: list[District], blocks: list[Block], plan: Plan) -> None:
    """After the planned renames, sibling names must still be unique (DB constraint)."""
    renamed = {c.row_id: c.values["name_en"] for c in plan.changes if "name_en" in c.values}
    inserted = {c.row_id: c.values for c in plan.changes if c.kind == "insert"}
    seen: dict[tuple[str, str, str], uuid.UUID] = {}
    problems: list[str] = []
    for kind, rows, parent_attr in (
        ("districts", districts, "state_id"),
        ("blocks", blocks, "district_id"),
    ):
        for row in rows:
            name = renamed.get(row.id, row.name_en)
            parent = getattr(row, parent_attr)
            key = (kind, str(parent), name.casefold())
            if key in seen and seen[key] != row.id:
                problems.append(f"{kind}: renaming would duplicate a sibling name {name!r}")
            seen[key] = row.id
    for row_id, values in inserted.items():
        parent = values.get("state_id") or values.get("district_id")
        kind = "districts" if "state_id" in values else "blocks"
        key = (kind, str(parent), values["name_en"].casefold())
        if key in seen:
            problems.append(f"{kind}: inserted name {values['name_en']!r} duplicates a sibling")
        seen[key] = row_id
    if problems:
        raise OperatorRejectedError(problems)


async def _load_existing(
    session: TransactionSession,
) -> tuple[list[State], list[District], list[Block]]:
    """Read the current rows under row locks (called after the advisory lock).

    ``FOR UPDATE`` stops an operator edit that committed after this read from being
    overwritten by a plan built on the stale values (a lost update of a reviewed
    translation). Such an edit does not take the advisory lock, so the row lock is
    what protects it.
    """
    states = list((await session.execute(select(State).with_for_update())).scalars())
    districts = list((await session.execute(select(District).with_for_update())).scalars())
    blocks = list((await session.execute(select(Block).with_for_update())).scalars())
    return states, districts, blocks


def _build_plan(
    dataset: Dataset, states: list[State], districts: list[District], blocks: list[Block]
) -> Plan:
    plan = Plan()
    _plan_states(dataset, states, plan)
    _plan_districts(dataset, districts, plan)
    _plan_blocks(dataset, blocks, plan)
    _check_final_names(districts, blocks, plan)
    return plan


def _tally(plan: Plan, report: RunReport, totals: dict[str, int]) -> None:
    for change in plan.changes:
        counts: EntityCounts = report.counts(change.entity)
        if change.kind == "insert":
            counts.inserted += 1
        elif change.kind == "update":
            counts.updated += 1
        else:
            counts.unchanged += 1
        if change.preserved:
            counts.preserved += 1
    for entity, total in totals.items():
        report.counts(entity).absent = total - len(plan.matched.get(entity, set()))


_MODELS: Final[dict[str, type[State] | type[District] | type[Block]]] = {
    "states": State,
    "districts": District,
    "blocks": Block,
}


async def _apply(session: TransactionSession, plan: Plan) -> None:
    for change in plan.changes:
        model = _MODELS[change.entity]
        if change.kind == "insert":
            await session.execute(
                insert(model).values(
                    id=change.row_id, is_active=True, sort_order=0, **change.values
                )
            )
        elif change.kind == "update":
            await session.execute(
                update(model).where(model.id == change.row_id).values(**change.values)
            )


async def run_import(
    sessionmaker: object,
    directory: Path,
    *,
    apply: bool = True,
    allow_synthetic: bool = False,
) -> RunReport:
    """Validate the dataset, plan against the database, and (unless dry-run) write atomically.

    Every rejection is raised before the first write. A failure during the write
    rolls the whole transaction back, so the database is never partially imported.
    """
    dataset = load_dataset(directory, allow_synthetic=allow_synthetic)
    report = RunReport(dry_run=not apply)
    if dataset.manifest.synthetic:
        report.warnings.append(
            f"dataset {dataset.manifest.dataset_id} is SYNTHETIC: "
            "test data, not production geography"
        )
    async with UnitOfWork(sessionmaker) as uow:  # type: ignore[arg-type]
        session = uow.session
        await take_reference_lock(session)
        states, districts, blocks = await _load_existing(session)
        plan = _build_plan(dataset, states, districts, blocks)
        _tally(
            plan,
            report,
            {"states": len(states), "districts": len(districts), "blocks": len(blocks)},
        )
        if apply:
            await _apply(session, plan)
    return report


def describe_manifest(manifest: Manifest) -> dict[str, object]:
    """Non-sensitive manifest summary for logs and the operator report."""
    return {
        "dataset_id": manifest.dataset_id,
        "synthetic": manifest.synthetic,
        "identifier_system": IDENTIFIER_SYSTEM,
        "source_name": manifest.source_name,
        "source_version": manifest.source_version,
        "retrieved_on": manifest.retrieved_on,
        "records": {entity: spec.records for entity, spec in manifest.files.items()},
    }


__all__ = [
    "COLUMNS",
    "ENTITY_TYPES",
    "MANIFEST_NAME",
    "Dataset",
    "Manifest",
    "describe_manifest",
    "load_dataset",
    "load_manifest",
    "run_import",
]
