# Implementation progress

All modules are PLANNED; no code or tests supplied. Status options: PLANNED / IMPLEMENTED / SANDBOX_VERIFIED / CI_VERIFIED / REVIEWED / MERGED / STAGING_VERIFIED / BLOCKED. Record PR, commit, migration and command evidence per row.

| Prompt | Module | Status | Evidence |
|---|---|---|---|
| 00 | Project bootstrap | CI_VERIFIED | PR #2 (open, awaiting owner review); branch `arena/73cd857f-mokama-v1`; base `fe05e299`. CI run 48018653166 (**pull_request**): all 4 jobs success — py3.11, py3.12, dependency audit, workflow syntax. Local: 116 pytest passed, ruff/ruff-format/mypy clean, `/healthz` 200 / `/readyz` 200 (live) / 503 (dependency down), PostgreSQL 16.16, Redis 6.2.14, 4/4 extensions, pip-audit clean. Docker build NOT RUN. No migration. |
| 01 | Core platform | PLANNED | — |
| 02 | Database schema and migrations | PLANNED | — |
| 03 | Reference data | PLANNED | — |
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

### CI result — PY3.11 + PY3.12 GREEN

```text
$ gh api repos/AJBiswojit/mokama-v1/actions/runs/48018653166
run status: completed | conclusion: success | event: pull_request

$ gh api .../runs/48018653166/jobs
success  dependency audit
success  workflow syntax
success  py3.11 / lint+types+tests
success  py3.12 / lint+types+tests
```

Two defects were found by CI and fixed in follow-up commits (see below). This is
the first green pull_request run; `CI_VERIFIED` means the gates executed on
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
