"""The repository's own validation scripts must pass.

CI runs these as separate steps; running them here too means a contributor gets
the same failure locally without reading the workflow file. These are cheap
(sub-second) and catch documentation drift, Dockerfile rot and stale lockfiles.
"""

from __future__ import annotations

import os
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
    spec.loader.exec_module(module)

    assert set(module.SUPPORTED_PYTHONS) == {"3.11", "3.12"}
    for version in module.SUPPORTED_PYTHONS:
        assert module._check(version) == 0, f"lockcheck failed when run as {version}"


def test_lock_check_rejects_an_unsupported_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lock generated for an unsupported interpreter must be refused."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("build_lock2", ROOT / "scripts" / "build_lock.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    monkeypatch.setattr(module, "SUPPORTED_PYTHONS", ("3.12",))
    assert module._check("3.12") == 1


# --- dedicated migration database (final verification, item 4) -------------


def _derive_migration_url(database_url: str) -> str:
    """Run the derivation script the Makefile and CI use, and return its stdout."""
    completed = subprocess.run(
        [sys.executable, "scripts/derive_migration_db_url.py"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": database_url},
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def test_migration_database_url_is_derived_as_a_sibling_test_database() -> None:
    """The migration suite destroys a schema, so it must get its own database.

    The name is derived in one place so the Makefile, CI and the fixture cannot
    disagree. It must stay a *test* database, or the guard would (rightly) refuse
    it and a mis-derived name could point somewhere destructive.
    """
    from sqlalchemy.engine import make_url

    def name_of(url: str) -> str:
        return str(make_url(url).database)

    derived = _derive_migration_url("postgresql+asyncpg://u:p@h:5432/mokama_test")
    assert name_of(derived) == "mokama_migrations_test"

    # Already derived: unchanged, so the helper is idempotent.
    assert name_of(_derive_migration_url(derived)) == "mokama_migrations_test"

    # Any other test database gets the suffix rather than being reused.
    assert name_of(_derive_migration_url("postgresql+asyncpg://u:p@h:5432/scratch_test")) == (
        "scratch_migrations_test"
    )


@pytest.mark.parametrize(
    "unsafe",
    [
        "postgresql+asyncpg://u:p@h:5432/mokama_prod",
        "postgresql+asyncpg://u:p@h:5432/mokama",
        "postgresql+asyncpg://u:p@h:5432/postgres",
    ],
)
def test_derived_migration_database_is_never_a_production_name(unsafe: str) -> None:
    """A production URL must not silently produce a writable target."""
    completed = subprocess.run(
        [sys.executable, "scripts/derive_migration_db_url.py"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": unsafe},
        timeout=60,
        check=False,
    )
    assert completed.returncode != 0, f"{unsafe} was accepted"
    assert "UnsafeTestTargetError" in completed.stderr or "not a test database" in (
        completed.stderr
    ), completed.stderr


def test_service_version_assertion_covers_postgres_16_and_redis_7() -> None:
    """The version gate must actually be wired into CI, not merely exist.

    Without this, a floating service tag could change what "CI green" means while
    the audit keeps claiming PostgreSQL 16 and Redis 7.
    """
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()

    assert "scripts/assert_service_versions.py" in workflow, (
        "CI must assert the service versions it runs against"
    )
    assert "--expect-redis-major 7" in workflow, "CI runs Redis 7 and must enforce it"

    script = (ROOT / "scripts" / "assert_service_versions.py").read_text()
    assert "REQUIRED_POSTGRES_MAJOR = 16" in script
    assert "CERTIFIED_REDIS_MAJORS = (6, 7)" in script


def test_ci_provides_a_dedicated_migration_database() -> None:
    """The migration suite runs `downgrade base`; it must not share a database."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()

    assert "MIGRATION_TEST_DATABASE_URL" in workflow
    assert "mokama_migrations_test" in workflow
    assert "Create the dedicated migration test database" in workflow
