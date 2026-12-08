#!/usr/bin/env python3
"""Validate .github/workflows/*.yml offline.

GitHub Actions YAML is not executable in the Arena sandbox and run logs are not
accessible (docs/PREFLIGHT.md section 1: GitHub Actions "PARTIAL"). What *can* be
verified here is structure: YAML parses, triggers exist, the Python matrix covers
3.11 and 3.12, service containers use PostgreSQL 16 and Redis 7, and the required
gates (ruff, mypy, pytest, audit, docs) are present.

Exit code 0 = valid structure, 1 = problems.
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"

problems: list[str] = []
checks: list[str] = []


def fail(message: str) -> None:
    problems.append(message)


def ok(message: str) -> None:
    checks.append(message)


def _all_run_commands(job: dict[str, object]) -> str:
    collected: list[str] = []
    steps = job.get("steps", [])
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                collected.append(step["run"])
    return "\n".join(collected)


def main() -> int:
    if not WORKFLOWS.is_dir():
        fail(".github/workflows is missing")
        return report()

    files = sorted(WORKFLOWS.glob("*.y*ml"))
    if not files:
        fail("no workflow files found")
        return report()

    for path in files:
        try:
            data = yaml.safe_load(path.read_text())
        except yaml.YAMLError as exc:
            fail(f"{path.name}: invalid YAML ({exc})")
            continue
        if not isinstance(data, dict):
            fail(f"{path.name}: root is not a mapping")
            continue
        if "jobs" not in data or not isinstance(data["jobs"], dict):
            fail(f"{path.name}: no jobs defined")
            continue
        triggers = data.get("on") if "on" in data else data.get(True)
        if not triggers:
            fail(f"{path.name}: no trigger ('on') defined")
        ok(f"{path.name}: parsed, {len(data['jobs'])} job(s), triggers ok")

        jobs = data["jobs"]
        job_text = "\n".join(
            _all_run_commands(job) for job in jobs.values() if isinstance(job, dict)
        )
        job_blob = yaml.safe_dump(jobs)

        if path.name == "ci.yml":
            matrix = str(job_blob)
            for version in ('"3.11"', "'3.11'", "3.11", '"3.12"', "'3.12'", "3.12"):
                if version in matrix:
                    break
            else:
                fail("ci.yml: matrix does not mention Python 3.11/3.12")
            if "3.11" not in matrix or "3.12" not in matrix:
                fail("ci.yml: matrix must test both Python 3.11 and 3.12")
            else:
                ok("ci.yml: Python 3.11 and 3.12 matrix present")

            if "postgres:16" not in matrix:
                fail("ci.yml: no postgres:16 service")
            else:
                ok("ci.yml: postgres:16 service present")

            if "redis:7" not in matrix:
                fail("ci.yml: no redis:7 service")
            else:
                ok("ci.yml: redis:7 service present")

            required_commands = {
                "ruff check": "ruff lint gate",
                "ruff format --check": "ruff format gate",
                "mypy": "mypy gate",
                "pytest": "pytest gate",
                "check_docs.py": "docs consistency gate",
                "check_test_environment.py": "test isolation gate",
                "report_pytest_failures.py": "sanitized test failure diagnostics",
            }
            for needle, label in required_commands.items():
                if needle not in job_text:
                    fail(f"ci.yml: missing {label} ({needle!r})")
                else:
                    ok(f"ci.yml: {label} present")

            if "pip_audit" not in job_text and "pip-audit" not in job_text:
                fail("ci.yml: no dependency audit step")
            else:
                ok("ci.yml: dependency audit present")

            if "pull_request" not in str(triggers):
                fail("ci.yml: must run on pull_request")
            else:
                ok("ci.yml: runs on pull_request")

            for job_name, job in jobs.items():
                if not isinstance(job, dict):
                    fail(f"ci.yml: job {job_name} is not a mapping")
                    continue
                if "timeout-minutes" not in job:
                    fail(f"ci.yml: job {job_name} has no timeout-minutes")
                if "runs-on" not in job:
                    fail(f"ci.yml: job {job_name} has no runs-on")
            ok("ci.yml: every job has runs-on and timeout-minutes")

    return report()


def report() -> int:
    for line in checks:
        print(f"PASS {line}")
    if problems:
        print()
        for problem in problems:
            print(f"FAIL {problem}", file=sys.stderr)
        return 1
    print("\nCI workflow structure is valid.")
    print("NOTE: this does not prove the workflow runs green on GitHub.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
