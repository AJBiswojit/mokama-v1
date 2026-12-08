"""The repository's own validation scripts must pass.

CI runs these as separate steps; running them here too means a contributor gets
the same failure locally without reading the workflow file. These are cheap
(sub-second) and catch documentation drift, Dockerfile rot and stale lockfiles.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


def run_script(name: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / name), *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )


@pytest.mark.parametrize(
    "script",
    [
        "check_docs.py",
        "validate_docker_config.py",
        "validate_ci_workflow.py",
    ],
)
def test_repository_check_scripts_pass(script: str) -> None:
    result = run_script(script)
    assert result.returncode == 0, f"{script} failed:\n{result.stdout}\n{result.stderr}"
    assert "FAIL" not in result.stdout
    assert "FAIL" not in result.stderr


def test_lockfiles_exist_and_are_pinned() -> None:
    for name in ("requirements.lock", "requirements-dev.lock"):
        path = ROOT / name
        assert path.exists(), f"{name} is missing; run make lock"
        lines = [
            line
            for line in path.read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        assert lines, f"{name} is empty"
        unpinned = [line for line in lines if "==" not in line]
        assert not unpinned, f"{name} contains unpinned entries: {unpinned[:5]}"
        assert "AUTO-GENERATED" in path.read_text()


def test_lockfile_check_mode_passes() -> None:
    result = run_script("build_lock.py", "--check")
    assert result.returncode == 0, result.stderr


def test_lockfiles_do_not_leak_sandbox_tooling() -> None:
    """The brief forbids freezing unrelated sandbox packages."""
    forbidden = ("redislite", "pgserver", "embedded-postgres")
    for name in ("requirements.lock", "requirements-dev.lock"):
        text = (ROOT / name).read_text().lower()
        for package in forbidden:
            assert package not in text, f"{name} contains sandbox tooling: {package}"


def test_lockfile_does_not_contain_secret_values() -> None:
    dev_lock = (ROOT / "requirements-dev.lock").read_text()
    assert "secret" not in dev_lock.lower()


def test_env_example_is_tracked_but_no_env_file_is() -> None:
    assert (ROOT / ".env.example").exists()
    tracked = subprocess.run(
        ["git", "ls-files", ".env"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert tracked.stdout.strip() == "", "a real .env file is tracked by git"


def test_capability_report_is_unmodified_in_this_change() -> None:
    """Prompt 00 requirement 7: preserve docs/CAPABILITY_REPORT.md."""
    result = subprocess.run(
        ["git", "diff", "--name-only", "origin/main", "--", "docs/CAPABILITY_REPORT.md"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    if result.returncode != 0:  # pragma: no cover - no origin/main available
        pytest.skip("origin/main is not available to compare against")
    assert result.stdout.strip() == "", "docs/CAPABILITY_REPORT.md was modified"


def test_lock_check_accepts_any_supported_interpreter() -> None:
    """A lock built on 3.11 must validate when checked from 3.12 (and vice versa).

    This is exactly what CI does: one lockfile, installed on both matrix legs.
    The regression it guards: the check used to compare against the *running*
    interpreter and failed the 3.12 leg.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("build_lock", ROOT / "scripts" / "build_lock.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]

    assert set(module.SUPPORTED_PYTHONS) == {"3.11", "3.12"}
    for version in module.SUPPORTED_PYTHONS:
        assert module._check(version) == 0, f"lockcheck failed when run as {version}"


def test_lock_check_rejects_an_unsupported_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lock generated for an unsupported interpreter must be refused."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("build_lock2", ROOT / "scripts" / "build_lock.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]

    monkeypatch.setattr(module, "SUPPORTED_PYTHONS", ("3.12",))
    assert module._check("3.12") == 1
