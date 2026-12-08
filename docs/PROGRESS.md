# Implementation progress

## Prompt 03 — reference data (2026-12-08, active)

Implementation is on `arena/8d593eb4-mokama-v1`, based on `main` at `5cbc8ce`.
Owner approval: "PROMPT 03 APPROVED IMPLEMENTATION", with D1–D8. Prompt 02 is
**MERGED** (PR #4); the earlier "PR #4 open" wording is superseded and corrected
above. Prompt 04 has not begun.

- Migration: `0005_reference_data_contract` extends `0004_schema_integrity`. The
  Alembic chain is linear. `alembic check` reports no drift. Tables: 65 ORM tables
  (no new table); columns and constraints change as described in
  `docs/SCHEMA_INVENTORY.md`.
- Settings: 59 registry entries, 58 seeded, 12 public. Derived and env-only keys
  are not stored. Operator values survive reseeding.
- Geography: the importer validates a manifest, checksums and a CSV contract
  before writing. It is proven only against the **synthetic** fixture
  (`tests/fixtures/locations_synthetic/`). **Production Odisha geography is not
  imported, and is incomplete** until a verified LGD export is supplied. See
  `docs/DATA_IMPORT.md`.
- Pincodes are deferred (D3).
- Known inconsistency recorded, not refactored: two `PaymentMode` enums (D-03-15).

Gates are recorded in the Prompt 03 evidence below.

## Prompt 03 — evidence (2026-12-08)

Final head: `a070c60d0578281b7fe3e84156d5f07ccf3e44b6` (fix commit `a8450ff`).

### CI
- First run on `1f19bce` (run 48103296077): **failed**, 10 migration tests on py3.11 and py3.12.
- Cause, reproduced locally: fresh-database fixtures ran `CREATE DATABASE`. Under a role without CREATEDB, the same 10 tests fail with `permission denied to create database`. CI's comment says the pipeline must not depend on CREATEDB.
- Fix (`a8450ff`): the fixtures reset the schema of the single pre-created, owned `mokama_migrations_test` and reinstall the four extensions. No test was weakened.
- Final head run 48107536597: py3.11 and py3.12 `lint+types+tests` **success**, dependency audit **success**, workflow syntax **success**. CI job logs were not retrievable from the sandbox.

### Local gates (final tree, PostgreSQL 16.16, Redis 6.2.14, Python 3.11.2)
- Tests: **583 passed, 0 skipped** (unit 374, integration 209). Baseline 447.
- Coverage: 92.96% (floor 85%).
- Ruff check and format, strict mypy (111 files), `check_docs`, `validate_docker_config`, `build_lock --check`: pass.
- `alembic upgrade head` → `0005_reference_data_contract (head)`; `alembic check`: "No new upgrade operations detected" (exit 0).
- Migration suite also passes under a role without CREATEDB on a pre-created owned database. Known limitation: `test_runtime_database_role_is_real_restricted_and_non_owner` (Prompt 02) needs CREATEROLE, which CI's role has.
- Redis 7 has **not** been run locally (sandbox has Redis 6.2; PyPI offers no Redis 7 build). CI runs Redis 7.

### Seed and import (back-to-back reruns, `mokama_test`)
- Seed run 1 and run 2: trades 0 inserted, 0 updated, 15 unchanged; employer categories 0/0/10 unchanged; settings 0/0/58 unchanged; exit 0.
- Import (synthetic, `--allow-synthetic`) run 1 and run 2: states 0/0/1 unchanged, districts 0/0/2, blocks 0/0/3; exit 0.
- UUID check: md5 of all IDs in trades, employer_categories, states, districts, blocks, and settings keys are identical before and after reruns.
- Refusals: import without `--allow-synthetic` exits 1; missing dataset exits 1; rejected datasets write nothing.

### Notes
- Earlier "rerun" notes for seed and import were invalid. The integration suite's reference fixtures had emptied `mokama_test`, so those runs inserted. The back-to-back runs above are the valid evidence.
- Production Odisha geography: **incomplete**. No verified LGD export is in the repository.

## Prompt 02 — schema, migrations and CI failure correction (2026-12-08, merged)

Historical record. Implementation was on `arena/64ab8f70-mokama-v1`; PR #4 is now
MERGED. Prompt 01 remains the immutable migration ancestor.

- Confirmed original CI root cause was a test URL rendering bug: `str(SQLAlchemy
  URL)` masks the password by default (`***`). The sandbox's trust-auth PostgreSQL
  accepted it; GitHub password-auth rejected it in
  `test_runtime_database_role_is_real_restricted_and_non_owner`. A fresh local
  SCRAM-auth PostgreSQL reproduced `InvalidPasswordError`; passing the `URL`
  object directly fixes it and the restricted-role authentication test now passes.
- CI diagnostics expose only safe test names/type/line and an allowlisted runtime
  role stage; no assertion bodies, connection strings or credentials. The exact
  test failure is now identifiable through GitHub check annotations despite
  inaccessible log downloads.
- Fresh isolated cluster: PostgreSQL 16.16, Redis 7.2.7; `mokama_test` and
  dedicated destructive `mokama_migrations_test` owned by `mokama`, with all four
  extensions. Host password auth uses SCRAM. A fresh first migration created
  `mokama_app` with restricted flags; authenticated login, effective grants and
  denial of protected DML/DDL passed. Downgrade preserves the cluster-wide role.
- ORM registry and migrated database inventory: 65 tables (64 Prompt 02 + Prompt
  01 `idempotency_keys`). Linear head `0004_schema_integrity`; fresh upgrade,
  upgrade from 0001 with record preservation, downgrade/re-upgrade, explicit
  special-constraint tests and `alembic check` pass.
- Mandatory gates: **157 integration + 290 unit = 447 passed, 0 skipped**;
  full coverage **94.16%** (85% floor). Includes reservation overlap/adjacency,
  inactive rows, cross-entity FK and nullable-scope uniqueness, durable operation
  key behavior after HTTP-key expiry, and financial-ledger lock/posting tests.
- Ruff/format, full strict mypy, all 9 documentation checks, CI/Docker config,
  lockfile consistency and `pip-audit -r requirements.lock --strict` pass.
  Docker build/runtime and native Python 3.12 remain NOT RUN in Arena.
- CI investigation: push run `48082122175` failed both Python matrix integration
  gates at `test_unbalanced_posted_ledger_group_fails_at_commit`, while audit and
  workflow syntax passed. PR run `48082136103` on the same exact SHA
  `dd01f184feb64b9eb6d4d0875b2863f768f3f93d` passed both complete matrix jobs,
  dependency audit, and workflow syntax. The earlier failure did not reproduce
  in the CI-equivalent dedicated migration database (migration module: 25 passed)
  or local `make ci-tests`; the cause is unconfirmed and no test/protection was
  weakened. CI_VERIFIED on that SHA. No production migration; payment service
  behavior and nightly ledger verification remain deferred.

Status options: PLANNED / IN_PROGRESS / IMPLEMENTED / SANDBOX_VERIFIED / CI_VERIFIED / REVIEWED / MERGED / STAGING_VERIFIED / BLOCKED. Historical rows retain Prompt 00/01 evidence; Prompt 02 current state is recorded above.

| Prompt | Module | Status | Evidence |
|---|---|---|---|
| 00 | Project bootstrap | CI_VERIFIED | PR #2 (open, awaiting owner review); branch `arena/73cd857f-mokama-v1`; base `fe05e299`. CI run 48018653166 (**pull_request**): all 4 jobs success — py3.11, py3.12, dependency audit, workflow syntax. Local: 116 pytest passed, ruff/ruff-format/mypy clean, `/healthz` 200 / `/readyz` 200 (live) / 503 (dependency down), PostgreSQL 16.16, Redis 6.2.14, 4/4 extensions, pip-audit clean. Docker build NOT RUN. No migration. |
| 01 | Core platform | CI_VERIFIED | PR #3 left open and unmerged by the agent; see Prompt 01 evidence below. |
| 02 | Database schema and migrations | MERGED | PR #4 **MERGED** into `main` at merge commit `5cbc8ce`; P02 head `8ee30f4a69a17a3db5d885b3f71147dd15118f5e` per PR metadata. Verified in its own run: PR run 48082136103 passed all 4 required jobs; local `make ci-tests` 447 passed, 0 skipped, 94.16%. The local clone is shallow, so ancestry was not re-checked locally. Reconciling the list and view timestamps is not required for this status. |
| 03 | Reference data | CI_VERIFIED | Branch `arena/8d593eb4-mokama-v1`, base `5cbc8ce`. Migration `0005_reference_data_contract` (head). Settings registry, cache and invalidation, seed, LGD importer (synthetic-validated only), six `/api/v1/ref` endpoints. Production geography **incomplete**: no verified LGD data is in the repository. See the Prompt 03 section and `docs/DECISIONS.md` D-03-01 to D-03-15. |
| 04 | Authentication (workers and employers) | PLANNED | — |
| 05 | Profiles, files, consents, review submission | PLANNED | — |
| 06 | Admin authentication, roles, approvals, audit log, settings | PLANNED | — |
| 07 | Notifications | PLANNED | — |
| 08 | Honour engine | PLANNED | — |
| 09 | Scheduler (deadline engine) | PLANNED | — |
| 10 | Jobs | PLANNED | — |
| 11 | Discovery, ranking, match blasts, job feed | PLANNED | — |
| 12 | Job requests and booking steps | PLANNED | — |
| 13 | Payments core (ledger, provider interface, mock provider, webhooks) | PLANNED | — |
| 14 | Escrow flows (fund, release, refund, compensation, top-up, reconciliation) | PLANNED | — |
| 15 | Per-day work execution | PLANNED | — |
| 16 | Hourly work execution | PLANNED | — |
| 17 | Disputes | PLANNED | — |
| 18 | Admin console APIs | PLANNED | — |
| 19 | AI module | PLANNED | — |
| 20 | Privacy, consent enforcement, data lifecycle | PLANNED | — |
| 21 | Real payment provider adapter | PLANNED | — |
| 22 | Hardening, performance and observability | PLANNED | — |
| 23 | Deployment, CI/CD, runbooks | PLANNED | — |
| 24 | Final audit | PLANNED | — |

---

## Prompt 00 — evidence detail (2026-12-08, Arena sandbox)

Environment: Python 3.11.2, Linux x86_64, 2 vCPU, PostgreSQL 16.16 (npm embedded),
Redis 6.2.14 (redislite). No Docker.

### Repository verification (STEP 1) — PASS

```text
git rev-parse HEAD         -> fe05e2991377d7769c2587d69415c38841f40911
git rev-parse origin/main  -> fe05e2991377d7769c2587d69415c38841f40911
git branch --show-current  -> arena/73cd857f-mokama-v1
git status --short         -> (clean)
```

All required V3.1 files present (`README_FIRST.md`, `AGENTS.md`, `CLAUDE.md`,
`docs/MASTER_CONTEXT.md`, `CAPABILITY_REPORT.md`, `PREFLIGHT.md`, `SANDBOX.md`,
`SESSION_TEMPLATE.md`, `DECISIONS.md`, `PROGRESS.md`, `HANDOVER.md`,
`guide/PART_M_v3_contracts.md`, `guide/PART_C_architecture.md`,
`prompts/PROMPT_00.md`, 25 prompt files, 13 guide parts).

### Sandbox services (STEP 3) — PASS

```text
$ bash scripts/sandbox_services.sh start
postgres: running on 127.0.0.1:5432 (databases: mokama_dev, mokama_test)
redis: PONG on 127.0.0.1:6379

$ bash scripts/sandbox_services.sh status
pg_ctl: server is running (PID: 1489)
PONG

$ bash scripts/sandbox_services.sh verify
PostgreSQL server_version_num=160016
mokama_dev: four extensions present
mokama_test: four extensions present
redis_version:6.2.14
Redis round trip and DB isolation passed.
```

The supplied script worked unchanged (no fix required).

### Test-environment gate (STEP 3) — PASS

```text
$ python scripts/check_test_environment.py --require-services
PASS isolated test database: mokama_test
PASS isolated Redis namespace: db 1
PASS postgres: PostgreSQL 16.16, 4/4 extensions
PASS redis: Redis 6.2.14 db=1
test environment ready
```

Negative cases also verified (`exit=1` both times, development targets refused):

```text
DATABASE_URL=<DEV_DATABASE_URL> python scripts/check_test_environment.py
FAIL database 'mokama_dev' is not a test database; refusing a destructive test operation

REDIS_URL=<DEV_REDIS_URL> python scripts/check_test_environment.py
FAIL Redis database index 0 is not a test namespace; allowed: [1]
```

### API liveness / readiness against a real process (STEP 5) — PASS / FAIL-as-expected

```text
$ uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8011
$ curl /healthz
{"status":"ok","service":"MoKama API","version":"0.1.0","app_env":"dev",
 "request_id":"f9054c425f0948349c3279bb330689ab"}            HTTP=200

$ curl /readyz
{"status":"ok", ... "checks":{"database":{"status":"ok","detail":"PostgreSQL 16 reachable,
 "latency_ms":19.0},"redis":{"status":"ok","detail":"Redis 6.2.14 reachable","latency_ms":1.0}},
 "background":{"worker":{"status":"not_implemented",...},"scheduler":{"status":"not_implemented",...},
 "outbox_publisher":{"status":"not_implemented",...}}}        HTTP=200

$ curl /nope
{"error":{"code":"NOT_FOUND","message":"Not Found","details":{},
 "request_id":"5ce12f0d0b304aa0a7c694f3fa6a267e"}}            HTTP=404

# second instance started with REDIS_URL pointing at a closed port 6399
$ curl /healthz  -> HTTP=200   (liveness unaffected by dependency loss)
$ curl /readyz   -> HTTP=503   (readiness reported the outage)
```

### Automated checks (STEP 5)

| Check | Result | Command output |
|---|---|---|
| pytest | **PASS** | `84 passed in 2.13s` |
| coverage | **PASS** | `TOTAL 88.75%` (600 statements, 62 missed; 102 branches, 11 missed); floor `--cov-fail-under=85` enforced |
| ruff check | **PASS** | `All checks passed!` |
| ruff format --check | **PASS** | `56 files already formatted` |
| mypy app | **PASS** | `Success: no issues found in 40 source files` |
| docs consistency | **PASS** | `All 9 documentation checks passed.` |
| docker config consistency | **PASS** | `Docker configuration is syntactically consistent.` |
| CI workflow structure | **PASS** | `CI workflow structure is valid.` |
| lockfile currency | **PASS** | `build_lock.py --check` exit 0 |
| pip-audit (runtime lock) | **PASS** | `No known vulnerabilities found` |
| pip-audit (dev lock) | **PASS** | `No known vulnerabilities found` |
| alembic upgrade head | **PASS (no-op)** | exit 0; no revision exists yet (schema is Prompt 02) |
| Docker build / compose up | **NOT RUN** | Docker is not installed in Arena |
| GitHub Actions green | **NOT RUN** | workflow pushed with the PR; run not observed in this session |

### Test inventory (116)

| File | Tests | What it proves |
|---|---:|---|
| `tests/unit/test_config_safeguards.py` | 38 | MOCK, default/short secrets, missing JWT secrets, wildcard CORS, test phone numbers and local storage are refused in prod; all problems reported together; secrets never echoed; dev/test unaffected |
| `tests/unit/test_test_guards.py` | 21 | only test-shaped databases and Redis db 1 are accepted; `mokama_dev`, `postgres`, prod URLs refused; credentials never leaked in guard errors |
| `tests/integration/test_health_endpoints.py` | 17 | `/healthz` 200 with everything down; `/readyz` 200 healthy, 503 for db down / redis down / both down / blackholed host; background = `not_implemented`; extensions required; request-id handling; error envelope; OpenAPI |
| `tests/unit/test_worker_placeholders.py` | 7 | ARQ registers no functions; scheduler and outbox refuse to run; `describe()` agrees with `/readyz` |
| `tests/unit/test_project_checks.py` | 11 |
| `tests/unit/test_redaction.py` | 19 | DSN credentials, labelled secrets, private IPs, loopback-on-dynamic-port, single-line/bounded output, never raises |
| `tests/integration/test_suite_execution.py` | 3 | meta-tests: required env present, PostgreSQL 16 + 4 extensions, Redis 6.2/7 in the test namespace — **fail** rather than skip | docs/Docker/CI validators pass; locks pinned, current, free of sandbox tooling; `.env` untracked; `CAPABILITY_REPORT.md` unmodified |

### Test-environment independence (found by CI, fixed)

The first CI run failed in this step because
`test_production_rejects_default_app_secret_used_by_dev_defaults` read the *ambient*
environment (`Settings()`) to discover the shipped default secret; CI exports
`APP_SECRET`, so the test saw a rotated value and could not fail as intended.
That was a genuine test defect, not an environment problem. Fixed by promoting the
shipped defaults to named constants (`DEV_DEFAULT_APP_SECRET`,
`DEV_DEFAULT_OTP_HMAC_SECRET`) that both the validator and the tests reference.
Verified afterwards in three environments: plain sandbox env, CI-like env
(`APP_ENV=test` with CI secrets exported) and no-services env
(`69 passed, 13 skipped`, integration tests skip rather than fail).

### CI round 2 (lockfile currency on the 3.12 leg) — fixed

`py3.11` went green. `py3.12` failed at **Lockfiles are current**:
`build_lock.py --check` required the lock header to name the *running*
interpreter, but one lockfile is generated on 3.11 and installed on both matrix
legs by design. The check now accepts any interpreter in `SUPPORTED_PYTHONS`
(3.11, 3.12) and refuses anything outside it, and two tests pin that behaviour
(including a simulated 3.12 run and an unsupported-target rejection). CI run
logs for the failing leg were only partly readable because the log blob host is
outside this sandbox's network allowlist; the failing step was identified from
the job's step list and job annotations instead.

### CI result — final SHA `b7346ac` — GREEN

```text
$ gh api .../actions/runs/48045344284   (pull_request)
  success  dependency audit
  success  py3.11 / lint+types+tests
  success  py3.12 / lint+types+tests
  success  workflow syntax

$ gh api .../actions/runs/48045333560   (push, same SHA)
  success  py3.11 / lint+types+tests
  success  py3.12 / lint+types+tests
  success  workflow syntax
  success  dependency audit
```

A third red run (`5931c13`, py3.11 only, integration gate) was **intermittent**:
the commit touched documentation only. The jobs API shows every leg on its own
runner (`runner_id` differs), so cross-job contention was not the cause; the
failure reproduced zero times in 15 consecutive local gate runs. The remaining
in-job hazard was found and removed: both rate-limit modules called `FLUSHDB` on
the shared Redis db 1, which deletes counters belonging to any other process using
that namespace. Isolation is now per-test unique key namespaces with no flush.
Gate sequence run twice back to back after the change: 279 unit, 418 passed / 2
skipped, coverage 91.24% both times, and again as a non-superuser.

`CI_VERIFIED` means the gates executed on
GitHub, not that staging or production behaviour was exercised.

### Pre-merge review (2026-12-08) — 5 defects found and fixed

| # | Defect | Severity | Fix |
|---|---|---|---|
| 1 | `/readyz` returned internal host:port from driver errors (unauthenticated endpoint) | High | `app/core/redaction.py`; wired into db + redis probes |
| 2 | `ALLOWED_ORIGINS=[" * "]` bypassed the production wildcard check (direct-construction path) | Medium | normalise before comparing; `_split_csv` normalises lists |
| 3 | `-m unit` never selected integration files, so an all-skipped run passed | High | marker by directory + `integration_guard` meta-tests that fail instead of skipping + CI gates |
| 4 | No coverage floor; a shrunk suite could pass | Medium | `--cov-fail-under=85` in CI and make |
| 5 | `app_client_app` fixture was an unused async generator | Low | plain fixture returning the app |

Tests added: 14 redaction, 7 config-safeguard (wildcard/casing/env path),
3 integration-execution guards, 3 health (500 envelope body, topology,
connection-error path). Totals: 84 -> 116 tests; integration 14 -> 20.

Two of the defects (1 and 3) were **not detectable by the original suite** — the
review added the coverage that would have caught them.

### Future test ownership

- Scheduler heartbeat and its readiness wiring: **Prompt 09**.
- Full Part C5 configuration matrix and `app/core` platform modules: **Prompt 01**.
- Migration on empty + previous-version upgrade: **Prompt 02**.
- Real MinIO contract test: **Prompt 23** (CI/staging, not Arena).
- `docker build` + `compose up`: **owner machine or CI**; must not be marked verified in Arena.

## Prompt 01 — Core platform (2026-12-08, Arena sandbox)

Branch `arena/73cd857f-mokama-v1`, base `288b1d9`. Scope: `app/core/*` plus the
shared test foundation. **No** business logic, business table or business
endpoint.

### Preflight — PASS
`origin/main` = `288b1d9` (Prompt 00 merge) is an ancestor of the branch;
reviewed head `14cb54f`; tree clean at start. PostgreSQL 16.16 and Redis 6.2.14
up via `scripts/sandbox_services.sh`.

### Gate matrix

| Gate | Command | Result |
|---|---|---|
| Fixtures/types | `ruff check app tests scripts` | **PASS** |
| Formatting | `ruff format --check app tests scripts` | **PASS** (80 files) |
| Strict typing | `mypy` — declared scope, and now the *enforced* scope in CI too | **PASS** (81 files) |
| Typing (CI form) | `mypy app` | **PASS** (50 files) |
| Integration gate | `pytest -m integration` | **PASS** |
| Unit gate | `pytest -m unit` | **PASS** |
| Full + coverage | `pytest --cov=app --cov-fail-under=85` | **PASS — 91.04%** |
| Migration upgrade | `alembic upgrade head` on empty DB | **PASS** |
| Migration downgrade | `alembic downgrade base` | **PASS** (schema fully removed) |
| Migration drift | `alembic check` | **PASS** (no pending changes) |
| Dependency audit | `pip-audit -r requirements.lock` | **PASS** (no known vulns) |
| Docs consistency | `scripts/check_docs.py` | **PASS** (9 checks) |
| CI workflow shape | `scripts/validate_ci_workflow.py` | **PASS** |
| Docker config shape | `scripts/validate_docker_config.py` | **PASS** (syntax only) |
| GitHub CI (push + pull_request) | `gh api .../actions/runs` | **PASS — 8/8 jobs** on `d0e19f3` |
| `docker build` / `compose up` | — | **NOT RUN** (no Docker in Arena) |
| Production deployment | — | **NOT VERIFIED** |

### Test inventory — 418 passed, 2 skipped (after pre-merge audit)

| Suite | Tests | Covers |
|---|---|---|
| `tests/unit/test_config_c5.py` | 45 | all 37 C5 variables, production guards |
| `tests/unit/test_config_safeguards.py` | 22 | Prompt 00 safeguards (preserved) |
| `tests/unit/test_errors_envelope.py` | 31 | envelope shape, no secret leakage |
| `tests/unit/test_i18n.py` | 25 | en/hi/or key parity, no human-review claim |
| `tests/unit/test_clock_pagination_security.py` | 53 | clock, cursors, Argon2id, randomness |
| `tests/unit/test_log_masking.py` | 21 | nested redaction incl. exception payloads |
| `tests/unit/test_redaction.py` | 19 | DSN/URL/PII masking (Prompt 00) |
| `tests/integration/test_uow_postgres.py` | 22 | transaction semantics on real PostgreSQL |
| `tests/integration/test_idempotency_postgres.py` | 33 | reservation, fencing, replay, crashes |
| `tests/integration/test_ratelimit_redis.py` | 18 | sliding window, concurrency, outage |
| `tests/integration/test_ratelimit_dependency.py` | 9 | FastAPI dependency path, headers, 503 |
| `tests/integration/test_error_handlers.py` | 24 | every handler stamps `X-Request-ID` |
| `tests/integration/test_migrations.py` | 11 | upgrade/downgrade/drift/constraints |
| `tests/integration/test_durable_key_contract.py` | 2 skipped | `future_contract` (Prompt 02/13 tables) |
| remaining Prompt 00 suites | 64 | unchanged |

The 2 skips are deliberate and registered: they can only run once Prompt 02 and
Prompt 13 create the operation tables.

### Concurrency and crash evidence

- **Idempotency:** two simultaneous `reserve` calls on the same key produce one
  `ACQUIRED` and one `IN_PROGRESS`; the loser cannot complete; a reclaimed
  reservation rejects the stale owner's `complete`/`release`; a crash after
  reservation is recoverable by lease expiry; replay returns the stored body with
  `Set-Cookie` stripped.
- **Rate limiting:** 20 parallel requests against a limit of 5 admit exactly 5;
  boundary test yields T,T,T,F with `Remaining` 2,1,0,0 and `Retry-After` 60; a
  dead Redis (port 6399) yields 503 `RATE_LIMIT_UNAVAILABLE` on a fail-closed
  policy and degrades only on `public_read` when both settings opt out.
- **Uniqueness:** `test_counter_grows_with_each_request` pins the regression where
  a fixed ZSET member made the limit never fire.

### Order independence

The full suite was run three times in different file orders (default; migrations
last; migrations first) → **418 passed, 2 skipped** every time. This caught a
real leak: a test-only scratch table was created but never dropped, which broke
the migration tests whenever they ran afterwards. It is now fixture-scoped.

### CI result — PY3.11 + PY3.12 GREEN (final SHA `d0e19f3`)

```text
$ gh api repos/AJBiswojit/mokama-v1/actions/runs/48034953335
ci | completed | success | sha=d0e19f3 | event=pull_request
  success  dependency audit
  success  workflow syntax
  success  py3.11 / lint+types+tests
  success  py3.12 / lint+types+tests

$ .../actions/runs/48034921446   (same SHA, push event)  -> success, same four jobs
```

`CI_VERIFIED` means the gates executed on GitHub for `d0e19f3`; it does not mean
staging or production behaviour was exercised. Log and artifact *blobs* remain
unreachable from this sandbox's allowlist, so the conclusions come from the
runs/jobs API rather than the raw logs.

### Security findings

| # | Finding | Severity | Status |
|---|---|---|---|
| 1 | `dict_tracebacks` logged frame **locals** (plaintext secrets, tokens) | High | **Fixed** — scrubbed from the event |
| 2 | stdlib-formatted messages (`... password hunter2`) bypassed key masking | High | **Fixed** — inline label scrub |
| 3 | Rate limiter never fired (fixed ZSET member) | High | **Fixed** + regression test |
| 4 | Unhandled 500 had an empty `request_id`; body/header could disagree | Medium | **Fixed** — scope-pinned id |
| 5 | A test leaked a scratch table into the schema | Low | **Fixed** — fixture-scoped |

Not fixed here (out of scope, recorded for later prompts): Hindi/Odia catalogue
strings are machine-generated and **not** human-reviewed; payment webhooks and
durable financial recovery must not rely on Redis rate limiting alone (Prompts
13–14); `docker build`/`compose up` and a real MinIO contract test remain
unverified in Arena.

### Remaining limitations

- `app/db/migrations/env.py` is excluded from coverage: Alembic runs it in a
  subprocess and pytest can never import it. The migrations themselves are
  covered by `tests/integration/test_migrations.py`.
- Redis 7 compatibility is by code inspection and Lua API choice; only Redis
  6.2.14 is available in this sandbox.
- Python 3.12 is exercised by CI, not in this sandbox (3.11.2).


## Prompt 01 — pre-merge audit (2026-12-08)

Adversarial review of PR #3 against real PostgreSQL 16.16 and Redis 6.2.14.
Status: the implementation was accepted provisionally; this pass looked for what
the suite was **not** testing.

### Defects found and corrected — 5

| # | Severity | Defect | Evidence |
|---|---|---|---|
| 1 | **Critical** | `client_ip` trusted the left-most `X-Forwarded-For` unconditionally | 12/12 requests admitted against a limit of 5 (OTP, fail-closed) |
| 2 | **High** | Committed 4xx stored and replayed; validation error bricked the key | `first 400 -> retry 400`, then after the fix `retry 201` |
| 3 | **High** | `wait_for_completion` reclaimed without committing; false `IDEMPOTENCY_IN_PROGRESS` | abandoned reservation → 409 despite no active owner |
| 4 | **Medium** | Client `X-Request-ID: <script>alert(1)</script>` reflected into header, logs and body | echoed verbatim before the fix; replaced after |
| 5 | **Medium** | CI ran `mypy app` while config declared `app, scripts, tests` | 25 errors outside `app/` were unenforced |

Two further correctness gaps were closed as required behaviour rather than bugs:
cursors can now bind a caller, and "commit exactly once" is asserted by counting
SQLAlchemy `commit` events (state-only assertions cannot see a double commit).

### What was verified rather than assumed

| Area | Evidence |
|---|---|
| Crash after commit | retried request replayed 201; business work executed **1×** for 2 attempts |
| Crash mid-transaction | table created inside the transaction rolled back; no reservation row left |
| Oversized response | 201 with a 256 KB+ body → mutation rolled back, reservation released, no replay record |
| Idempotency concurrency | 2 simultaneous reservations → 1 acquired, 1 in-progress |
| Rate limiting | 40 parallel hits across **two independent Redis clients**, limit 10 → exactly 10 admitted |
| Rate-limit memory | ZSET never exceeded the limit; 50 denied requests left the set at 10 entries |
| Rate-limit keys | `mokama:rl:otp_request:f3a47ce5...` — phone number absent |
| Retry-After | 60 s for a 60 s window; key TTL 61 000 ms |
| Log redaction | 9 secret classes redacted from real emitted JSON lines; `timed out after 5s` and a safe field preserved |
| Error correlation | `/boom`, `/bad`, `/missing` → body id == header id; no internal detail in the 500 body |
| Config guards | 7 production-bypass attempts all refused; RECORD_ONLY accepted; no secret echoed |
| Migration | upgrade → downgrade → upgrade on empty DB; `alembic check` clean; scratch-table leak separated from schema change |
| Skip mechanism | `--strict-markers` plus a test pinning the deferral to exactly 2 registered contract tests |

### Final gate matrix (post-audit)

| Gate | Result |
|---|---|
| ruff check + format | **PASS** (82 files) |
| mypy, declared scope | **PASS** (81 files) |
| `pytest -m integration` | **PASS** — 139 passed, 2 skipped |
| `pytest -m unit` | **PASS** — 284 passed |
| full suite + coverage floor | **PASS** — 423 passed, 2 skipped, **91.03%** |
| migration upgrade/downgrade/check | **PASS** |
| pip-audit | **PASS** (no known vulnerabilities) |
| docs / CI-shape / Docker-shape | **PASS** |
| order independence (3 orders) | **PASS** — same result each time |
| GitHub CI on final SHA | recorded after push |
| `docker build` / production deploy | **NOT RUN / NOT VERIFIED** |


### CI investigation — one red run on `740fb77`

The `push` run's `py3.12` leg failed step 16 (`pytest` full suite) while the
`pull_request` run — the **same SHA** — was green, and `py3.11` passed in both.
Two identical jobs on one SHA disagreeing means nondeterminism, so the log was not
assumed to be flaky-by-nature.

- Log/artifact blobs remain unreachable from this sandbox (known limitation), so
  the failure was reconstructed from the job step list, then reproduced locally.
- Local reproducibility: 10 sequential full-suite runs, all green. `pytest-randomly`
  and `xdist` are not installed, so ordering is deterministic.
- Root cause: `test_migrations.py` ran `alembic downgrade base` against the
  **shared** test database. `actions/checkout@v4` and `setup-python` run before the
  service containers on this runner, so the failing push job started ~2 s after the
  PR job on the same machine and the same PostgreSQL/Redis services.
- Fix: the migration module creates and drops its own database
  (`mokama_migrations_test`). Verified 6/6 sequential runs afterwards.
- Honest limit: deliberately running two *full suites* concurrently against one
  database still fails, because `test_idempotency_postgres.py` truncates shared
  tables and `test_ratelimit_redis.py` uses fixed counter keys. That configuration
  is not what the pipeline does — each matrix leg gets its own runner and services —
  and it is recorded as fixture hygiene rather than a product defect.

A second red run followed, deterministically, on `0cd59f0`: the integration gate
failed on both legs because the scratch-database fixture called `pytest.skip` when
the role could not create a database, and CI's `POSTGRES_USER` role is **not** a
superuser (my local `mokama` role *was*, which is why the failure was invisible
locally). Eleven migration tests disappeared from the run and the gate correctly
refused it. Isolation is now best-effort: create the scratch database when
allowed, otherwise run serially against the shared database and log
`migration_scratch_database_unavailable`. Nothing is skipped.
Verified as both superuser and non-superuser: **418 passed, 2 skipped** each.

### CI result — final SHA `73015ff` — GREEN

```text
$ gh api repos/AJBiswojit/mokama-v1/actions/runs/48042934299   (pull_request)
  success  dependency audit
  success  workflow syntax
  success  py3.11 / lint+types+tests
  success  py3.12 / lint+types+tests

$ .../actions/runs/48042923542                                 (push, same SHA)
  success  workflow syntax
  success  py3.11 / lint+types+tests
  success  py3.12 / lint+types+tests
  success  dependency audit
```

`CI_VERIFIED` means the gates executed on GitHub for `73015ff`; staging and
production behaviour were not exercised. CI-side per-test counts are not recorded
because the log/artifact blobs are unreachable from this sandbox - the counts
above are local runs, and the CI conclusions come from the jobs API.
