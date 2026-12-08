# MoKama backend

Backend for MoKama: a marketplace connecting daily-wage workers with employers in
rural and semi-urban India (launch district: Odisha). Employers post jobs, send a
10-minute job request, the worker accepts, the employer funds the work into
escrow, the work happens per-day or per-hour, the employer approves, and the
money is released to the worker.

> **Status: Prompt 00 (project bootstrap) only.**
> There is no business logic, no schema and no job processing yet. The API
> exposes two health signals and nothing else. Background components
> (worker, scheduler, outbox publisher) exist as honest placeholders and report
> `not_implemented` in `/readyz`. See `docs/PROGRESS.md` for what is actually done.

## Prerequisites

| Tool | Version | Notes |
|---|---|---|
| Python | 3.11 or 3.12 | The code must run on both; CI tests both. |
| PostgreSQL | 16 | Extensions: `pgcrypto`, `btree_gist`, `pg_trgm`, `citext`. |
| Redis | 6.2 or 7 | 7 in production/CI; the sandbox runs 6.2 and the code must work on both. |
| Docker + Compose | any recent | Only for a developer machine or CI. **Not available in the Arena sandbox.** |

There are two supported ways to run dependencies:

* **Developer machine / CI** — Docker Compose (`make up`).
* **Arena sandbox (no Docker)** — native services via `scripts/sandbox_services.sh` (`make sandbox-up`).

## Quick start with Docker (developer machine)

```bash
cp .env.example .env          # then edit secrets for anything beyond local dev
make up                       # api, worker, postgres:16, redis:7, minio
curl -s http://127.0.0.1:8000/healthz   # {"status":"ok",...}
curl -s http://127.0.0.1:8000/readyz    # 200 when postgres + redis are healthy
```

API docs: <http://127.0.0.1:8000/docs> (OpenAPI at `/openapi.json`).

> Docker usage has **not** been executed in the arena sandbox (no Docker there).
> `make docker-validate` checks the Dockerfile and compose file for consistency only.

## Quick start without Docker (Arena sandbox)

```bash
bash scripts/sandbox_services.sh start     # PostgreSQL 16 + Redis 6.2
bash scripts/sandbox_services.sh verify    # versions, 4 extensions, Redis round trip
eval "$(bash scripts/sandbox_services.sh env)"   # DATABASE_URL / REDIS_URL
```

`make sandbox-up` does all three steps in one command, and `make test-sandbox`
additionally runs the whole suite against the verified services.

## Install and run the API locally

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"    # or: make venv
eval "$(bash scripts/sandbox_services.sh env)"
make run                                       # uvicorn on 0.0.0.0:8000, reload
```

## Health signals

| Endpoint | Meaning | Behaviour |
|---|---|---|
| `GET /healthz` | **Process liveness** | 200 whenever the process can answer HTTP. Never touches PostgreSQL or Redis, so a database outage does not restart a healthy process. |
| `GET /readyz` | **Dependency readiness** | Probes PostgreSQL 16 (version + all four extensions) and Redis (6.2+) for real, with bounded timeouts. 503 when either is unavailable. Background components are reported as `not_implemented`. |

Example readiness payload:

```json
{
  "status": "ok",
  "checks": {
    "database": {"status": "ok", "detail": "PostgreSQL 16 reachable, 4 extensions present"},
    "redis": {"status": "ok", "detail": "Redis 6.2.14 reachable"}
  },
  "background": {
    "worker": {"status": "not_implemented", "required": false},
    "scheduler": {"status": "not_implemented", "required": false},
    "outbox_publisher": {"status": "not_implemented", "required": false}
  }
}
```

## Tests

Tests read `DATABASE_URL` and `REDIS_URL` from the environment and never need
Docker or testcontainers. They refuse to run against a database that is not
isolated for testing (`mokama_test`, `*_test`, `test_*`) and refuse Redis
database 0 (development) in favour of database 1.

```bash
make test-sandbox     # start + verify services, then the full suite
make test             # full suite (services already running)
make test-unit        # no services required
make test-int         # integration tests, real PostgreSQL + Redis
make coverage         # coverage report
```

Guard rails can be exercised directly:

```bash
python scripts/check_test_environment.py --require-services
```

## Quality gates

```bash
make lint          # ruff check
make format-check  # ruff format --check
make typecheck     # mypy (strict) on app/
make audit         # pip-audit against the installed environment
make docs-check    # canonical documentation consistency
make docker-validate
make ci            # all of the above plus the test suite
```

CI (`.github/workflows/ci.yml`) runs Python 3.11 and 3.12 with `postgres:16` and
`redis:7` services: locked install, extension setup, isolation check, ruff,
mypy, docs check, Docker consistency, pytest with coverage, and `pip-audit`
against `requirements.lock`.

## Project layout

```text
app/
  main.py            create_app(), lifespan, middleware, routers
  api/health.py      /healthz and /readyz
  core/              config, logging, request context, db/redis probes, errors, test guards
  modules/           one package per domain module (empty placeholders until their prompt)
  workers/           ARQ worker, scheduler loop, outbox publisher (placeholders)
  db/                models, migrations (Alembic), seeds
tests/               unit / integration / factories
scripts/             sandbox services, environment check, doc & config validation, lock builder
docker/              Dockerfile, postgres init scripts
docs/                canonical requirements and evidence (see docs/INDEX.md)
```

## Dependencies and locking

`pyproject.toml` declares compatible ranges; exact reproducibility comes from
`requirements.lock` (runtime) and `requirements-dev.lock` (runtime + dev), built
by `python3 scripts/build_lock.py` from a clean virtualenv — not by freezing the
sandbox environment. Regenerate with `make lock`; CI fails if the locks are stale.

Redis-py is pinned below 6 because `arq 0.28` requires `redis[hiredis]<6`.
See `docs/DECISIONS.md` for every dependency decision and its reason.

## Configuration

Every variable is documented in `.env.example` (Part C5). In `APP_ENV=prod` the
process refuses to start when:

* `PAYMENT_MODE=MOCK`,
* `APP_SECRET`, `JWT_SECRETS` or `OTP_HMAC_SECRET` are missing, too short, or a known default,
* `TEST_PHONE_NUMBERS` is non-empty,
* `ALLOWED_ORIGINS` contains `*`,
* `STORAGE_BACKEND=local`.

## Documentation

Start with `docs/INDEX.md`, then `docs/MASTER_CONTEXT.md` and
`docs/guide/PART_M_v3_contracts.md` (binding where older wording conflicts).
Session evidence lives in `docs/PROGRESS.md` and `docs/HANDOVER.md`;
decisions in `docs/DECISIONS.md`; build notes in `docs/CHANGELOG.md`.
