<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_C_architecture.md`

---

## PROMPT 00: Project bootstrap
**Depends on:** nothing. **Read:** Part C, Part B.

```text
TASK: Create the MoKama backend repository skeleton exactly as described in Part C2 of docs/guide/ (canonical modular requirements).

BUILD
1. Folder structure from C2 with empty package files and docs/DECISIONS.md, docs/CHANGELOG.md.
2. pyproject.toml with requires-python >=3.11 (CI tests both 3.11 and 3.12) and pinned dependency ranges: fastapi, uvicorn[standard], pydantic v2, pydantic-settings, sqlalchemy[asyncio] 2.x, asyncpg, alembic, redis, arq, httpx, structlog, argon2-cffi, pyjwt, pyotp, boto3 (or aiobotocore), python-multipart, orjson. Dev: pytest, pytest-asyncio, pytest-cov, factory-boy, freezegun or time-machine, ruff, mypy, pip-audit, locust.
3. docker/Dockerfile (multi-stage, non-root user), docker-compose.yml with services: api, worker, postgres:16 (with extensions pgcrypto, btree_gist, pg_trgm, citext created by an init script), redis:7, minio, mailpit (optional). Healthchecks on all.
4. .env.example listing every variable in Part C5 with safe dev defaults and comments.
5. Makefile targets: up, down, logs, migrate, makemigrations, seed, test, test-unit, test-int, lint, format, typecheck, audit.
6. ruff + mypy (strict for app/), pre-commit config, .github/workflows/ci.yml that runs lint, mypy, tests with postgres and redis services, pip-audit.
7. app/main.py with create_app(), lifespan hooks, GET /healthz (always 200 if process is up) and GET /readyz (checks database, redis; scheduler heartbeat check added later).
8. README.md with: prerequisites, make up, how to run tests, how to open the API docs.
9. Sandbox support (no Docker available in some environments): keep scripts/sandbox_services.sh (already provided in the repo; fix it if it breaks and explain the fix), add Makefile targets sandbox-up, sandbox-down, sandbox-env and test-sandbox, make every test read DATABASE_URL and REDIS_URL from the environment, and never require Docker or testcontainers inside tests. docker-compose stays for local machines and CI. CI matrix: Python 3.11 and 3.12, services postgres:16 and redis:7.

CONSTRAINTS: no business logic yet. Do not add packages outside the list without writing the reason in docs/DECISIONS.md.
```

**Done when:** `make sandbox-up` starts sandbox dependencies and API starts separately; Docker `make up` verified in CI/staging, `curl /healthz` returns 200, `make test` runs one passing smoke test, CI file is valid.


## V3 mandatory acceptance criteria
Create canonical-doc consistency check and sandbox Make targets; verify only actual commands run. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
