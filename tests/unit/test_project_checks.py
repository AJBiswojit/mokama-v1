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
