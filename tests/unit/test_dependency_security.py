"""Regression guards for the V3.1 ``orjson`` security hotfix (D-SEC-01).

``orjson 3.13.0`` carried four no-fix advisories (PYSEC-2026-4403/4404/4405/4406)
against a package the application never used. It was removed rather than
upgraded. These tests fail if it — or an equivalent unreviewed JSON accelerator —
is reintroduced, and they pin the serialization contract that removal must not
disturb.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.responses import JSONResponse

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
LOCKFILES = ("requirements.lock", "requirements-dev.lock")

#: The exact advisories the hotfix closed. None of them had a fix version, which
#: is why the package was removed instead of upgraded.
HOTFIX_ADVISORIES = frozenset(
    {"PYSEC-2026-4403", "PYSEC-2026-4404", "PYSEC-2026-4405", "PYSEC-2026-4406"}
)


def _constraint_lines(lockfile: str) -> dict[str, str]:
    """Map normalised distribution name -> pinned line for a lockfile."""
    pins: dict[str, str] = {}
    for line in (ROOT / lockfile).read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "==" not in stripped:
            continue
        name = stripped.split("==", 1)[0].replace("_", "-").replace(".", "-").lower()
        pins[name] = stripped
    return pins


@pytest.mark.parametrize("lockfile", LOCKFILES)
def test_vulnerable_json_accelerator_is_not_pinned(lockfile: str) -> None:
    """orjson must not come back without a new, reviewed decision."""
    pins = _constraint_lines(lockfile)
    assert "orjson" not in pins, (
        f"{lockfile} pins {pins['orjson']!r}; orjson 3.13.0 has unfixed advisories "
        f"{sorted(HOTFIX_ADVISORIES)} (docs/DECISIONS.md D-SEC-01)"
    )


def test_orjson_is_not_declared_in_pyproject() -> None:
    """A direct dependency declaration would reinstall it in production."""
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    declared = [line for line in pyproject.splitlines() if "orjson" in line.lower()]
    assert not declared, f"pyproject.toml still declares orjson: {declared}"


def test_orjson_is_not_in_the_lock_builder_expected_set() -> None:
    """build_lock.py asserts presence of every expected package; keep it in step.

    The only permitted mention is ``HOTFIX_DROPPED``, which keeps the package out
    of the constraint set so it cannot be pulled back in by a stale pin.
    """
    offending = [
        line.strip()
        for line in (ROOT / "scripts" / "build_lock.py").read_text(encoding="utf-8").splitlines()
        if "orjson" in line and "HOTFIX_DROPPED" not in line
    ]
    assert not offending, f"build_lock.py still references orjson: {offending}"


def test_orjson_is_not_resolvable_in_the_installed_environment() -> None:
    """Removal must reach the resolved environment, not just the declaration."""
    result = subprocess.run(
        [sys.executable, "-c", "import orjson"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0, "orjson is importable; the resolved environment is unsafe"


def test_json_response_keeps_the_framework_default_contract() -> None:
    """The app serializes with stdlib JSON: literal unicode, compact separators."""
    payload = {
        "name": "ଭୁବନେଶ୍ୱର",  # Odia
        "greeting": "भुवनेश्वर",  # Hindi
        "amount_paise": 125000,
        "flag": True,
        "none": None,
    }
    rendered = JSONResponse(content=payload).render(payload)
    expected = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")
    ).encode("utf-8")
    assert rendered == expected
    assert "ଭୁବନେଶ୍ୱର".encode() in rendered, "unicode must not be \\u-escaped"
    assert b", " not in rendered and b'": "' not in rendered, "compact separators changed"


def test_fastapi_does_not_bound_orjson_at_import_time() -> None:
    """FastAPI only imports orjson for the unused ORJSONResponse; it must be absent."""
    import fastapi.responses as responses

    assert responses.orjson is None, (
        "orjson is present in the environment and FastAPI bound it for ORJSONResponse"
    )
