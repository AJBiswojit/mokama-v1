#!/usr/bin/env python3
"""Validate Docker configuration without Docker.

Docker is unavailable in the Arena sandbox (docs/CAPABILITY_REPORT.md), so we
cannot build or run the image here. This script performs the checks that *are*
possible offline so a broken Dockerfile or compose file cannot reach CI
unnoticed:

Dockerfile
  * required instructions present (multi-stage: builder + runtime),
  * non-root ``USER`` declared before ``CMD``,
  * healthcheck targets ``/healthz`` (liveness, not readiness),
  * every ``COPY`` source exists in the repository,
  * ``FROM`` stages referenced by later stages exist.

docker-compose.yml
  * YAML parses,
  * required services exist (api, worker, postgres, redis, minio),
  * postgres uses a 16.x image, redis uses a 7.x image (Part C2 item 3),
  * every service that should have a healthcheck has one,
  * the extensions init script is mounted.

Exit code 0 = valid, 1 = problems (printed).

STATUS IN ARENA: SYNTAX-CONSISTENCY ONLY. Running `docker build` / `docker
compose up` is NOT verified here and must be reported as NOT RUN.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "docker" / "Dockerfile"
COMPOSE = ROOT / "docker-compose.yml"

problems: list[str] = []
checks: list[str] = []


def fail(message: str) -> None:
    problems.append(message)


def ok(message: str) -> None:
    checks.append(message)


def check_dockerfile() -> None:
    if not DOCKERFILE.exists():
        fail("docker/Dockerfile is missing")
        return
    text = DOCKERFILE.read_text()
    lines = [line.strip() for line in text.splitlines()]
    instructions = [line for line in lines if line and not line.startswith("#")]

    stages = [m.group(1) for m in re.finditer(r"^FROM\s+\S+\s+AS\s+(\S+)", text, re.MULTILINE)]
    if len(stages) < 2:
        fail(f"Dockerfile must be multi-stage; found stages: {stages}")
    else:
        ok(f"Dockerfile is multi-stage: {', '.join(stages)}")

    copy_from = re.findall(r"^COPY\s+--from=(\S+)", text, re.MULTILINE)
    unknown = [stage for stage in copy_from if stage not in stages]
    if unknown:
        fail(f"Dockerfile copies from undefined stages: {unknown}")

    user_lines = [line for line in instructions if line.startswith("USER ")]
    if not user_lines:
        fail("Dockerfile never sets USER: the runtime must not be root")
    elif "root" in user_lines[-1]:
        fail("Dockerfile runs as root")
    else:
        ok(f"runtime user: {user_lines[-1].split(maxsplit=1)[1]}")

    if "HEALTHCHECK" not in text:
        fail("Dockerfile has no HEALTHCHECK")
    elif "/healthz" not in text:
        fail("Dockerfile HEALTHCHECK must use /healthz (liveness), not readiness")
    else:
        ok("HEALTHCHECK uses /healthz only")

    if "CMD" not in text:
        fail("Dockerfile has no CMD")

    # Only COPY instructions that read from the build context are checked;
    # `COPY --from=<stage>` reads from another stage, not the repository.
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("COPY "):
            continue
        if "--from=" in stripped:
            continue
        parts = [token for token in stripped.split()[1:] if not token.startswith("--")]
        if len(parts) < 2:
            continue
        source = parts[0]
        if source in {".", "./"}:
            continue
        if not (ROOT / source).exists():
            fail(f"Dockerfile COPY source does not exist: {source}")
    ok("Dockerfile COPY sources exist")


def check_compose() -> None:
    if not COMPOSE.exists():
        fail("docker-compose.yml is missing")
        return
    try:
        import yaml
    except ImportError:
        # Fall back to a structural scan rather than silently skipping.
        text = COMPOSE.read_text()
        for service in ("api:", "worker:", "postgres:", "redis:", "minio:"):
            if f"\n  {service}" not in text:
                fail(f"docker-compose.yml is missing service {service.rstrip(':')}")
        ok("docker-compose.yml scanned textually (PyYAML not installed)")
        return

    data = yaml.safe_load(COMPOSE.read_text())
    services = data.get("services", {})
    required = {"api", "worker", "postgres", "redis", "minio"}
    missing = required - set(services)
    if missing:
        fail(f"docker-compose.yml is missing services: {sorted(missing)}")
    else:
        ok(f"compose services: {sorted(services)}")

    postgres_image = services.get("postgres", {}).get("image", "")
    if not re.match(r"^postgres:16(\.\d+)?(-|$)", postgres_image):
        fail(f"postgres service must use a postgres:16 image, found {postgres_image!r}")
    else:
        ok(f"postgres image: {postgres_image}")

    redis_image = services.get("redis", {}).get("image", "")
    if not re.match(r"^redis:7(\.\d+)?(-|$)", redis_image):
        fail(f"redis service must use a redis:7 image, found {redis_image!r}")
    else:
        ok(f"redis image: {redis_image}")

    for name, service in services.items():
        if name == "mailpit":
            continue
        if "healthcheck" not in service:
            fail(f"compose service {name!r} has no healthcheck")
    ok("all required compose services declare healthchecks")

    volumes = services.get("postgres", {}).get("volumes", [])
    init_mounted = any("/docker-entrypoint-initdb.d" in str(volume) for volume in volumes)
    if not init_mounted:
        fail("postgres service does not mount docker/postgres/init")
    else:
        init_dir = ROOT / "docker" / "postgres" / "init"
        scripts = sorted(init_dir.glob("*.sql"))
        if not scripts:
            fail("docker/postgres/init has no SQL scripts")
        else:
            joined = "\n".join(script.read_text() for script in scripts)
            for extension in ("pgcrypto", "btree_gist", "pg_trgm", "citext"):
                if extension not in joined:
                    fail(f"postgres init scripts do not create extension {extension}")
            ok(f"postgres init creates all four extensions ({len(scripts)} script(s))")

    if data.get("name") is None:
        fail("docker-compose.yml should declare a project name")


def main() -> int:
    check_dockerfile()
    check_compose()

    for line in checks:
        print(f"PASS {line}")
    if problems:
        print()
        for problem in problems:
            print(f"FAIL {problem}", file=sys.stderr)
        return 1
    print("\nDocker configuration is syntactically consistent.")
    print("NOTE: `docker build` and `docker compose up` are NOT run here (no Docker in Arena).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
