"""Geography CSV and manifest contract, validated without a database (D2)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from app.core.config import AppEnv
from app.modules.reference.geography_import import load_dataset
from app.modules.reference.operator import OperatorRejectedError

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "locations_synthetic"


def _rebuild_manifest(directory: Path, *, overrides: dict[str, Any] | None = None) -> None:
    """Recompute checksums and counts so only the deliberate defect remains."""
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
    for dotted, value in (overrides or {}).items():
        target: Any = manifest
        *parents, leaf = dotted.split(".")
        for part in parents:
            target = target[part]
        target[leaf] = value
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


@pytest.fixture
def dataset(tmp_path: Path) -> Path:
    target = tmp_path / "dataset"
    shutil.copytree(FIXTURE, target)
    return target


def _write(directory: Path, name: str, text: str) -> None:
    (directory / name).write_text(text, encoding="utf-8")


def _rejected(directory: Path, *, allow_synthetic: bool = True) -> list[str]:
    with pytest.raises(OperatorRejectedError) as raised:
        load_dataset(directory, allow_synthetic=allow_synthetic)
    return raised.value.problems


def test_the_synthetic_fixture_loads_with_the_expected_counts(dataset: Path) -> None:
    loaded = load_dataset(dataset, allow_synthetic=True)
    assert (len(loaded.states), len(loaded.districts), len(loaded.blocks)) == (1, 2, 3)
    assert loaded.manifest.synthetic is True


def test_synthetic_data_is_refused_unless_explicitly_allowed(dataset: Path) -> None:
    problems = _rejected(dataset, allow_synthetic=False)
    assert any("synthetic dataset refused" in p for p in problems)


def test_checksum_mismatch_is_rejected(dataset: Path) -> None:
    _write(dataset, "blocks.csv", (dataset / "blocks.csv").read_text(encoding="utf-8") + "\n")
    problems = _rejected(dataset)
    assert any("sha256 does not match" in p for p in problems)


def test_record_count_mismatch_is_rejected(dataset: Path) -> None:
    _rebuild_manifest(dataset, overrides={"files.blocks.records": 99})
    assert any("manifest records=99" in p for p in _rejected(dataset))


def test_wrong_header_is_rejected(dataset: Path) -> None:
    text = (dataset / "states.csv").read_text(encoding="utf-8")
    _write(dataset, "states.csv", text.replace("name_or", "name_odia"))
    _rebuild_manifest(dataset)
    assert any("header must be exactly" in p for p in _rejected(dataset))


def test_extra_column_is_rejected_rather_than_ignored(dataset: Path) -> None:
    lines = (dataset / "states.csv").read_text(encoding="utf-8").splitlines()
    lines[0] += ",pincode"
    lines[1] += ",751001"
    _write(dataset, "states.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    assert any("header must be exactly" in p for p in _rejected(dataset))


def test_pincode_is_not_an_accepted_column_in_this_prompt(dataset: Path) -> None:
    """D3: pincodes are deferred, so no pincode column is accepted anywhere."""
    lines = (dataset / "blocks.csv").read_text(encoding="utf-8").splitlines()
    lines[0] += ",pincode"
    lines[1:] = [line + ",751001" for line in lines[1:]]
    _write(dataset, "blocks.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    assert any("header must be exactly" in p for p in _rejected(dataset))


def test_duplicate_lgd_district_code_is_rejected(dataset: Path) -> None:
    lines = (dataset / "districts.csv").read_text(encoding="utf-8").splitlines()
    lines[2] = lines[2].replace("90012", "90011")
    _write(dataset, "districts.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    assert any("duplicate lgd_district_code" in p for p in _rejected(dataset))


def test_district_with_unknown_state_is_rejected(dataset: Path) -> None:
    lines = (dataset / "districts.csv").read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("9001,", "9999,", 1)
    _write(dataset, "districts.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    assert any("is not in states.csv" in p for p in _rejected(dataset))


def test_block_in_a_different_state_than_its_district_is_rejected(dataset: Path) -> None:
    lines = (dataset / "states.csv").read_text(encoding="utf-8").splitlines()
    lines.append("9002,XB,Synthetic State Beta,,,")
    _write(dataset, "states.csv", "\n".join(lines) + "\n")
    blocks = (dataset / "blocks.csv").read_text(encoding="utf-8").splitlines()
    blocks[1] = blocks[1].replace("9001,90011", "9002,90011", 1)
    _write(dataset, "blocks.csv", "\n".join(blocks) + "\n")
    _rebuild_manifest(dataset)
    assert any("belongs to state" in p for p in _rejected(dataset))


def test_block_with_unknown_district_is_rejected(dataset: Path) -> None:
    blocks = (dataset / "blocks.csv").read_text(encoding="utf-8").splitlines()
    blocks[1] = blocks[1].replace(",90011,", ",99999,", 1)
    _write(dataset, "blocks.csv", "\n".join(blocks) + "\n")
    _rebuild_manifest(dataset)
    assert any("is not in districts.csv" in p for p in _rejected(dataset))


def test_duplicate_block_name_within_a_district_is_rejected(dataset: Path) -> None:
    blocks = (dataset / "blocks.csv").read_text(encoding="utf-8").splitlines()
    blocks[2] = blocks[2].replace("Synthetic Block B", "Synthetic Block A")
    _write(dataset, "blocks.csv", "\n".join(blocks) + "\n")
    _rebuild_manifest(dataset)
    assert any("repeated in this district" in p for p in _rejected(dataset))


def test_non_digit_lgd_code_is_rejected(dataset: Path) -> None:
    lines = (dataset / "states.csv").read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("9001,", "90O1,", 1)
    _write(dataset, "states.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    assert any("lgd_state_code must be 1-16 digits" in p for p in _rejected(dataset))


def test_lowercase_state_code_is_rejected(dataset: Path) -> None:
    lines = (dataset / "states.csv").read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace(",XA,", ",xa,", 1)
    _write(dataset, "states.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    assert any("state_code must be 2-4 capital letters" in p for p in _rejected(dataset))


def test_too_many_and_too_few_fields_are_rejected(dataset: Path) -> None:
    lines = (dataset / "blocks.csv").read_text(encoding="utf-8").splitlines()
    lines[1] += ",extra"
    lines[2] = ",".join(lines[2].split(",")[:-1])
    _write(dataset, "blocks.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    problems = _rejected(dataset)
    assert any("too many fields" in p for p in problems)
    assert any("too few fields" in p or "required value" in p for p in problems)


def test_control_characters_are_rejected(dataset: Path) -> None:
    lines = (dataset / "districts.csv").read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("Synthetic District One", "Synthetic\x07District One")
    _write(dataset, "districts.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    assert any("control characters" in p for p in _rejected(dataset))


def test_required_name_must_be_present(dataset: Path) -> None:
    lines = (dataset / "districts.csv").read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("Synthetic District One", "   ")
    _write(dataset, "districts.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    assert any("required value missing: name_en" in p for p in _rejected(dataset))


def test_whitespace_and_unicode_normalisation_are_applied(dataset: Path) -> None:
    lines = (dataset / "districts.csv").read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("Synthetic District One", "  Synthetic District One  ")
    _write(dataset, "districts.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    loaded = load_dataset(dataset, allow_synthetic=True)
    assert loaded.districts[0].name_en == "Synthetic District One"


def test_byte_order_mark_is_accepted(dataset: Path) -> None:
    raw = (dataset / "states.csv").read_bytes()
    (dataset / "states.csv").write_bytes(b"\xef\xbb\xbf" + raw)
    _rebuild_manifest(dataset)
    assert len(load_dataset(dataset, allow_synthetic=True).states) == 1


def test_unsupported_identifier_system_is_rejected(dataset: Path) -> None:
    _rebuild_manifest(dataset, overrides={"identifier_system": "CENSUS_2011"})
    assert any("identifier_system must be" in p for p in _rejected(dataset))


def test_manifest_file_names_cannot_traverse_directories(dataset: Path) -> None:
    _rebuild_manifest(dataset, overrides={"files.states.path": "../states.csv"})
    assert any("bare file name" in p for p in _rejected(dataset))


def test_manifest_needs_a_source_version_or_retrieval_date(dataset: Path) -> None:
    _rebuild_manifest(
        dataset,
        overrides={"source.version": None, "source.retrieved_on": None},
    )
    assert any("source.version or source.retrieved_on" in p for p in _rejected(dataset))


def test_problems_are_reported_together_not_one_at_a_time(dataset: Path) -> None:
    lines = (dataset / "districts.csv").read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("9001,", "9999,", 1)
    lines[2] = lines[2].replace("90012", "90011")
    _write(dataset, "districts.csv", "\n".join(lines) + "\n")
    _rebuild_manifest(dataset)
    assert len(_rejected(dataset)) >= 2


def _load_import_script() -> Any:
    import importlib.util
    import sys as _sys
    from pathlib import Path as _Path

    script = _Path(__file__).resolve().parents[2] / "scripts" / "import_locations.py"
    spec = importlib.util.spec_from_file_location("import_locations_script", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    _sys.modules["import_locations_script"] = module
    spec.loader.exec_module(module)
    return module


class _ProdView:
    """Only ``app_env`` is read before the guard. A full prod Settings would fail its own
    secret validation first, which is a different (and also correct) refusal."""

    app_env = AppEnv.PROD


def test_the_import_script_refuses_synthetic_data_in_production(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--allow-synthetic`` in production is refused before any database path is opened.

    Asserts the reason, not just the exit code, and that no engine, session, Redis
    client or unit of work is created.
    """
    import json as _json

    module = _load_import_script()

    def _forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a database or Redis path was opened in the prod refusal")

    monkeypatch.setattr(module, "get_settings", lambda: _ProdView())
    monkeypatch.setattr(module, "create_operator_engine", _forbidden)
    monkeypatch.setattr(module, "operator_sessionmaker", _forbidden)
    monkeypatch.setattr(module, "create_redis", _forbidden)
    code = module.main(["--dataset-dir", str(FIXTURE), "--allow-synthetic"])
    assert code == module.EXIT_USAGE
    body = _json.loads(capsys.readouterr().out)
    assert body == {"ok": False, "rejected": ["--allow-synthetic is refused in prod"]}


def test_an_unflagged_synthetic_dataset_is_refused_in_production_before_any_write(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the flag, the loader refuses synthetic data before the unit of work opens.

    The engine is created lazily and never connects. The unit of work, which is the
    first point that can write, must never be constructed.
    """
    import json as _json

    import app.modules.reference.geography_import as importer
    from sqlalchemy.ext.asyncio import create_async_engine

    module = _load_import_script()

    class _NoWrites:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("the unit of work opened in a refused production run")

    # Lazy engine: constructing it opens no connection. Nothing is attempted against it.
    unreachable = create_async_engine("postgresql+asyncpg://nobody:x@127.0.0.1:1/none")
    monkeypatch.setattr(module, "get_settings", lambda: _ProdView())
    monkeypatch.setattr(module, "create_operator_engine", lambda _settings: unreachable)
    monkeypatch.setattr(importer, "UnitOfWork", _NoWrites)
    try:
        code = module.main(["--dataset-dir", str(FIXTURE)])
    finally:
        import asyncio

        asyncio.run(unreachable.dispose())
    assert code == module.EXIT_REFUSED
    body = _json.loads(capsys.readouterr().out)
    assert body["ok"] is False
    assert any("synthetic dataset refused" in reason for reason in body["rejected"])
