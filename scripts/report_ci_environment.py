#!/usr/bin/env python3
"""Write a sanitized, per-matrix CI environment and dependency snapshot."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.metadata as metadata
import json
import os
import platform
import re
import sys
import tomllib
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent
LOCK_PATTERN = re.compile(r"^([A-Za-z0-9_.-]+)==([^;\s]+)")
IMPORTANT_PACKAGES = (
    "pytest",
    "pytest-asyncio",
    "pytest-cov",
    "coverage",
    "greenlet",
    "gevent",
    "asyncpg",
    "sqlalchemy",
    "redis",
)


def _normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _locked_versions() -> dict[str, dict[str, str | None]]:
    expected: dict[str, str] = {}
    for lock_name in ("requirements.lock", "requirements-dev.lock"):
        for line in (ROOT / lock_name).read_text(encoding="utf-8").splitlines():
            match = LOCK_PATTERN.match(line.strip())
            if match:
                expected[_normalise(match.group(1))] = match.group(2)

    installed: dict[str, str] = {}
    for dist in metadata.distributions():
        name = dist.metadata["Name"]
        installed[_normalise(name)] = dist.version
    return {
        name: {"locked": version, "installed": installed.get(name)}
        for name, version in sorted(expected.items())
    }


def _runner_resources() -> dict[str, Any]:
    memory: dict[str, int] = {}
    with contextlib.suppress(OSError, ValueError):
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, value = line.split(":", 1)
            if key in {"MemTotal", "MemAvailable"}:
                memory[key] = int(value.strip().split()[0])
    try:
        load: list[float] | None = list(os.getloadavg())
    except OSError:
        load = None
    return {
        "cpu_count": os.cpu_count(),
        "memory_kib": memory,
        "load_average": load,
        "runner_os": os.environ.get("RUNNER_OS", platform.system()),
        "runner_arch": os.environ.get("RUNNER_ARCH", platform.machine()),
    }


async def _postgres_info(database_url: str) -> dict[str, Any]:
    if not database_url:
        return {"available": False, "reason": "DATABASE_URL_unset"}
    try:
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import create_async_engine

        engine = create_async_engine(
            database_url,
            pool_size=1,
            max_overflow=0,
            pool_timeout=2,
            connect_args={"timeout": 3.0, "command_timeout": 3.0},
        )
        try:
            async with asyncio.timeout(5):
                async with engine.connect() as connection:
                    version = (await connection.execute(text("SHOW server_version"))).scalar_one()
                    database_name = (
                        await connection.execute(text("SELECT current_database()"))
                    ).scalar_one()
            return {"available": True, "version": str(version), "database_name": str(database_name)}
        finally:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(1.0):
                    await engine.dispose()
    except Exception as exc:  # Keep exception messages/connection details private.
        return {"available": False, "error_type": type(exc).__name__}


def _redis_info(redis_url: str) -> dict[str, Any]:
    if not redis_url:
        return {"available": False, "reason": "REDIS_URL_unset"}
    client = None
    try:
        import redis

        client = redis.Redis.from_url(
            redis_url,
            socket_connect_timeout=2,
            socket_timeout=2,
            retry_on_timeout=False,
        )
        # Socket timeouts bound both connection and INFO calls without exposing
        # URL credentials or server-provided free-form strings.
        server = cast(dict[str, Any], client.info(section="server"))
        return {
            "available": True,
            "version": str(server.get("redis_version", "unknown")),
            "db_index": int(client.connection_pool.connection_kwargs.get("db", 0)),
        }
    except Exception as exc:
        return {"available": False, "error_type": type(exc).__name__}
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()


def _pytest_config() -> dict[str, Any]:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pytest_config = config.get("tool", {}).get("pytest", {}).get("ini_options", {})
    return {
        "asyncio_mode": pytest_config.get("asyncio_mode"),
        "asyncio_default_fixture_loop_scope": pytest_config.get(
            "asyncio_default_fixture_loop_scope"
        ),
        "addopts": pytest_config.get("addopts"),
    }


def _pytest_plugins() -> list[str]:
    try:
        return sorted(entry.name for entry in metadata.entry_points(group="pytest11"))
    except Exception:
        return []


def capture() -> dict[str, Any]:
    locks = _locked_versions()
    mismatches = [
        name for name, versions in locks.items() if versions["installed"] != versions["locked"]
    ]
    package_versions = {
        name: metadata.version(name)
        for name in IMPORTANT_PACKAGES
        if any(_normalise(name) == _normalise(item) for item in locks)
    }
    return {
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "sys_version": sys.version.split()[0],
        },
        "runner": _runner_resources(),
        "locked_dependency_versions": locks,
        "locked_dependency_count": len(locks),
        "locked_dependency_mismatch_count": len(mismatches),
        "locked_dependency_mismatches": mismatches,
        "pytest": {
            "version": metadata.version("pytest"),
            "plugins": _pytest_plugins(),
            "key_package_versions": package_versions,
            "configuration": _pytest_config(),
            "coverage_concurrency": ["thread", "greenlet"],
        },
        "services": {
            "postgres": asyncio.run(_postgres_info(os.environ.get("DATABASE_URL", ""))),
            "redis": _redis_info(os.environ.get("REDIS_URL", "")),
        },
        "effective_test_commands": {
            "integration": [
                "python",
                "scripts/run_pytest_with_diagnostics.py",
                "--phase",
                "integration",
                "--timeout-seconds",
                "3300",
                "--",
                "python",
                "-m",
                "pytest",
                "-m",
                "integration",
                "-vv",
                "--durations=25",
                "-o",
                "faulthandler_timeout=300",
                "--junitxml=integration-<python>.xml",
            ],
            "unit": [
                "python",
                "scripts/run_pytest_with_diagnostics.py",
                "--phase",
                "unit",
                "--",
                "python",
                "-m",
                "pytest",
                "-m",
                "unit",
                "-vv",
                "--durations=25",
                "-o",
                "faulthandler_timeout=300",
                "--junitxml=unit-<python>.xml",
            ],
            "full": [
                "python",
                "scripts/run_pytest_with_diagnostics.py",
                "--phase",
                "full",
                "--",
                "python",
                "-m",
                "pytest",
                "-vv",
                "--durations=25",
                "-o",
                "faulthandler_timeout=300",
                "--cov=app",
                "--cov-report=term-missing",
                "--cov-report=xml",
                "--cov-fail-under=85",
                "--junitxml=junit-<python>.xml",
            ],
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("ci-diagnostics/environment.json"))
    args = parser.parse_args(argv)
    report = capture()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    important = report["pytest"]["key_package_versions"]
    services = report["services"]
    print(
        "CI environment: "
        f"python={report['python']['version']} "
        f"cpu={report['runner']['cpu_count']} "
        f"locked_packages={report['locked_dependency_count']} "
        f"lock_mismatches={report['locked_dependency_mismatch_count']} "
        f"pytest={important.get('pytest')} "
        f"pytest_asyncio={important.get('pytest-asyncio')} "
        f"pytest_cov={important.get('pytest-cov')} "
        f"postgres={services['postgres'].get('version', 'unavailable')} "
        f"redis={services['redis'].get('version', 'unavailable')} "
        f"artifact={args.output}"
    )
    # The comparison is diagnostic only; mandatory CI gates determine success.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
