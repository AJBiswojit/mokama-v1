# Decisions and assumptions

- 2026-12-07: Build environment is the Arena sandbox (Workflow A). Evidence: docs/CAPABILITY_REPORT.md.
- 2026-12-07: Python target is 3.11+ (3.12 in CI and production) because the sandbox has 3.11.2.
- 2026-12-07: Code must work on Redis 6.2 and 7 (sandbox has 6.2.14).
- 2026-12-07: No Docker in the sandbox: tests read DATABASE_URL and REDIS_URL; services start with scripts/sandbox_services.sh.
- 2026-12-07: Storage has two adapters (S3 and local filesystem); tests use local filesystem.
- 2026-12-07: Escrow design is kept; real payment provider is chosen after the build; mock provider first.

(Add every new assumption below.)

## V3 proposed baseline
See V3_CHANGE_SUMMARY.md and Part M. Owner approval pending; no real payment or launch authorization implied. Record any owner-approved departure here and update canonical guide/tests together.

---

# Prompt 00 decisions (2026-12-08)

Owner-approved scope: Workflow A, Python 3.11+3.12, PostgreSQL 16, Redis 6.2+7,
boto3, freezegun, STORAGE_BACKEND/LOCAL_UPLOAD_DIR, STT/TTS/LLM API keys, no
Docker or apt-get in Arena, reproducible lockfile, session branch only.

## D-00-01 — `requires-python = ">=3.11,<3.13"`
Prompt 00's text says `>=3.11`; the owner brief explicitly requires
`>=3.11,<3.13`. The upper bound prevents an unnoticed install on 3.13, which is
outside the tested matrix. Revisit when 3.13 is added to CI.

## D-00-02 — redis-py pinned below 6 because of ARQ
Verified against the published wheel metadata: `arq 0.28.0` declares
`redis[hiredis]>=4.2.0,<6`. The resolved and locked version is
**redis-py 5.3.1**. This is a client-library constraint only; the *server*
versions we support are Redis 6.2 (sandbox) and Redis 7 (CI/production), and the
code avoids Redis-7-only commands. Do not "upgrade redis for latest" without
first checking ARQ, or dependency resolution will fail.

## D-00-03 — `httpx.ASGITransport` instead of Starlette `TestClient`
The installed FastAPI/Starlette emit a deprecation warning for `TestClient`
("install `httpx2`"). The suite treats warnings from our modules as errors, and
the async transport exercises the real async paths. Tests use
`tests/support.py` helpers; no test imports `TestClient`.

## D-00-04 — Liveness/readiness split (Part M8)
`/healthz` never touches PostgreSQL or Redis, so a dependency outage cannot
restart-loop a healthy process. `/readyz` probes both, requires PostgreSQL major
16 **and all four extensions**, and returns 503 when either is unavailable. The
scheduler heartbeat is deliberately absent until Prompt 09; its planned Redis
key is documented in `app/workers/scheduler_loop.py` so readiness and the engine
share one name.

## D-00-05 — Background components are reported, not simulated
`worker`, `scheduler` and `outbox_publisher` report `not_implemented` with
`required: false`, and the scheduler/outbox `start_*()` functions **raise**
instead of idling silently. A no-op loop is indistinguishable from a working one
to a supervisor or operator, which is the exact failure Part A4 describes in the
old system. Each module exposes `describe()` and `*_IMPLEMENTED` so the next
prompt flips one switch when the real component lands.

## D-00-06 — Production safeguards are enforced in `Settings`, not at call sites
`app/core/config.py` raises `ConfigurationError` from a model validator, so the
API, the worker and Alembic all fail closed at start-up. Prompt 00 blocks:
`PAYMENT_MODE=MOCK`, default/short `APP_SECRET`, `JWT_SECRETS` or
`OTP_HMAC_SECRET`, non-empty `TEST_PHONE_NUMBERS`, `ALLOWED_ORIGINS` containing
`*`, and `STORAGE_BACKEND=local`. The last two come from Part C5 and Part M7
("local adapter is dev/test only"); the rest are the owner-approved Prompt 00
list. Prompt 01 completes the rest of the Part C5 surface.

Two additions beyond the literal Prompt 00 list, both taken from the guide:
`STORAGE_BACKEND=local` is refused in production (Part M7) and `JWT_SECRETS`
must be present in production (Part C5). Error messages never echo a secret.

The shipped development defaults (`mokama-dev-only-secret-…`,
`mokama-dev-only-otp-hmac-…`) are registered as *known* unsafe values, so
copying `.env.example` into production fails instead of starting.

## D-00-07 — Test isolation guards live in code
`app/core/testguards.py` accepts only test-shaped database names
(`mokama_test`, `*_test`, `test_*`, `pytest_*`), explicitly refuses
`mokama_dev`, `mokama`, `postgres`, `template0/1` and `mokama_prod`, and refuses
Redis database 0 (development) in favour of database 1. `tests/conftest.py` and
`scripts/check_test_environment.py` both call these guards, so a misconfigured
`DATABASE_URL` fails the run instead of truncating development data.

## D-00-08 — Lockfiles are built from a clean venv, not from `pip freeze`
`scripts/build_lock.py` creates a throwaway virtualenv, installs only the
project, and pins the resulting closure into `requirements.lock` (runtime) and
`requirements-dev.lock` (runtime + dev). This satisfies "reproducible lockfile"
without freezing unrelated sandbox packages (redislite, pgserver) — which a
`pip freeze` of the sandbox environment would do. The project distribution
itself and interpreter build tooling (`pip`, `setuptools`, `wheel`) are excluded:
the first is not on PyPI, the second is not an application dependency. CI runs
`build_lock.py --check` so a stale lock is a failing build.

Resolved versions at Prompt 00 (Python 3.11.2, all audited clean):
fastapi 0.165.2, uvicorn 0.56.0, pydantic 2.14.4, pydantic-settings 2.16.4,
sqlalchemy 2.0.59, asyncpg 0.32.0, alembic 1.20.1, redis 5.3.1, arq 0.28.0,
httpx 0.29.0, structlog 25.5.0, argon2-cffi 25.1.0, pyjwt 2.15.1, pyotp 2.12.4,
boto3 1.44.20, python-multipart 0.0.34, orjson 3.13.0; dev: pytest 9.2.0,
pytest-asyncio 1.5.0, pytest-cov 7.1.0, factory-boy 3.3.3, freezegun 1.5.5,
ruff 0.17.6, mypy 2.4.1, pip-audit 2.10.1, locust 2.48.0.

## D-00-09 — SQLAlchemy pinned to the 2.0 line, not 2.1
`sqlalchemy[asyncio]>=2.0.30,<2.1`. The preflight report listed 2.1.10 as an
observed probe version, but Prompt 00 also says to pin "based on compatibility
tests, not blindly on the report's individual probe versions" and the project
stack is specified as SQLAlchemy 2.0 async. Staying on 2.0.59 avoids a 2.1
migration in the bootstrap prompt; Prompt 01 can revisit deliberately.

## D-00-10 — `python-multipart` range `>=0.0.9,<0.1`
The 0.0.x line is still pre-1.0; an upper bound of `<0.1` prevents an
unreviewed jump to a 1.0 API for file uploads (Prompt 05).

## D-00-11 — Docker is shipped but **not verified** in Arena
Docker is unavailable in the sandbox, so `docker build` / `docker compose up`
were NOT run and must not be reported as passing. What is verified is
configuration consistency: `scripts/validate_docker_config.py` checks the
multi-stage build, the non-root user, the `/healthz`-only healthcheck, that
every build-context `COPY` source exists, that compose uses `postgres:16` and
`redis:7`, that every required service declares a healthcheck, and that the init
script creates all four extensions. `docker compose config` and a real image
build remain outstanding.

## D-00-12 — `.pre-commit-config.yaml` is a supplied file, plus local hooks
The pack did not include a pre-commit config; Prompt 00 item 6 requires one.
Hooks: standard whitespace/YAML/TOML checks, ruff + ruff-format, local `mypy
app`, local docs-consistency and docker-consistency checks, and two guards that
block committing `.env` files, virtualenvs or upload data. Hooks are pinned by
tag so an update is a reviewable change.

## D-00-13 — `scripts/rebuild_guide.py` is untouched
It is a supplied working-pack file that regenerates `FULL_GUIDE_for_humans.md`,
`CLAUDE.md` and `AGENTS.md` from canonical sources. It is excluded from ruff so
it stays byte-identical, and `scripts/check_docs.py` runs it with `--check` to
prove the generated documents still match the canonical docs.

## D-00-14 — No `app/core` modules beyond the safeguards
Prompt 01 owns clock, errors subclasses, pagination, idempotency, ratelimit,
security, i18n, unit-of-work and masking. Prompt 00 ships only what the health
signals and safeguards need (`config`, `db`, `redis`, `logging`,
`request_context`, `errors`, `testguards`, `deps`) so no half-built platform code
has to be rewritten. `app/core/errors.py` already returns the Part B rule 11
envelope for every failure, including unhandled ones, so Prompt 01 only adds the
typed hierarchy on top.

## D-00-15 — `APP_ENV` has exactly three values (dev/test/prod)
Part C5 lists `APP_ENV` (dev/test/prod). There is no separate "staging" value;
L1 describes staging as production-like with mock providers, which the existing
values express without a fourth code path. If a distinct staging behaviour is
needed later, add it with an owner decision rather than by convention.

## Pre-merge review corrections (2026-12-08)

Five defects were found by the owner's final Prompt 00 review and fixed in the
same PR. They are recorded here because two of them were *invisible to the tests
that shipped with the implementation* - the review added the missing coverage.

### D-00-16 — `/readyz` redacts topology, not just credentials
Driver errors could reach the **unauthenticated** readiness body with the
internal host and port (``Error while reading from 10.20.30.41:6379``). Neither
driver leaked the password (both mask it), but the private network layout was
disclosed. New `app/core/redaction.py` masks DSN credentials, labelled secrets,
private/unspecified IPs, and any `host:port` whose port is not one of the
well-known service ports (5432, 6379). Loopback on a default port stays readable
because it adds nothing an anonymous caller does not already know. Applied in
`app/core/db.py::_short_error` and `app/core/redis.py::_one_line`.

### D-00-17 — CORS wildcard check normalises whitespace
`ALLOWED_ORIGINS=" * "` was rejected via the environment path (entries are
stripped) but accepted when `Settings` was constructed directly. The check now
compares `origin.strip()` and `_split_csv` normalises list input as well, so no
caller can smuggle a padded wildcard past a production safeguard.

### D-00-18 — Integration tests are proven to run
The review asked whether required integration tests can silently skip in CI.
They could: `pytest -m unit` never selected the integration files (module-level
`pytestmark` only *added* a marker), so a run in which every integration test
skipped still reported success. Fixes:
`tests/conftest.py::pytest_collection_modifyitems` marks by directory;
`tests/integration/test_suite_execution.py` holds three `integration_guard`
meta-tests that **fail** - never skip - when `DATABASE_URL`/`REDIS_URL` are
absent, when PostgreSQL is not 16, when one of the four extensions is missing, or
when Redis is outside the test namespace. CI gained an explicit
`pytest -m integration` gate and a separate `pytest -m unit` gate, plus
`--cov-fail-under=85` so a silently-shrunk suite cannot pass.
Verified: without services the gate exits 1 with 3 failures; with services 20
integration tests pass.

### D-00-19 — Coverage floor and a local mirror of the CI gates
`--cov-fail-under=85` is now enforced in CI and in `make coverage`; `make
ci-tests` runs the same three gates locally. Part K3 asks for >=85% for services;
the floor is applied to the whole package until service modules exist.

### D-00-20 — Dead fixture repaired
`tests/conftest.py::app_client_app` was declared `async` but yielded, so it was an
async generator fixture nothing consumed. It is now a plain fixture returning the
app, and `create_app` has no side effects outside lifespan.
