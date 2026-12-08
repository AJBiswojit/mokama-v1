# Session handover

## Current task — Prompt 02 schema, migrations and CI investigation (2026-12-08)

Status: **CI_VERIFIED on `dd01f184feb64b9eb6d4d0875b2863f768f3f93d`**. Work is on
assigned branch `arena/64ab8f70-mokama-v1`, based on
`d66e9e8ecd0d28ff3d2eecc4eba2b4d0824e93b9`. PR #4 stays open: do not merge it or
begin Prompt 03. An earlier push run failed twice at the deferred-ledger test;
the PR run on the same SHA passed all required jobs. The failure did not reproduce
in local CI-equivalent PostgreSQL runs; its cause remains unconfirmed.

- Prompt 01 remains unchanged at `0001_idempotency_keys`. Prompt 02 extends its
  chain to the single head `0004_schema_integrity`; the ORM registry has 65
  tables. See `docs/SCHEMA_INVENTORY.md` for verified traceability.
- Confirmed CI root cause: the runtime-role test converted a SQLAlchemy `URL`
  object to `str(URL)`, whose default rendering masks its password as `***`.
  The original sandbox's PostgreSQL used `trust` host authentication, hiding that
  test defect; CI uses password authentication and rejected the masked password.
  The test now passes the `URL` object directly to SQLAlchemy. A fresh local
  PostgreSQL cluster configured for SCRAM reproduced the original `InvalidPasswordError`
  before the fix and passed the same restricted-role login after it.
- Fresh isolated reproduction: PostgreSQL 16.16 and Redis 7.2.7; test databases
  `mokama_test` and `mokama_migrations_test` owned by CI-equivalent `mokama`;
  all four extensions present. The migration module creates/downgrades only
  `mokama_migrations_test`. Runtime role checks authenticate `mokama_app` and
  verify no admin attributes/membership, no DDL, and no ledger UPDATE/DELETE/
  TRUNCATE privileges. Downgrade leaves the cluster-wide role intact.
- Focused real-PostgreSQL tests cover clean upgrade, `0001` record preservation,
  downgrade/re-upgrade, Alembic head/drift, relationship contracts, durable
  uniqueness after HTTP-key expiry, valid/invalid ledger posting, rollback,
  compensating groups and a two-session insert/finalize race.
- Latest local gates: **157 integration + 290 unit = 447 passed; 0 skipped**,
  **94.16% coverage** (85% floor). Ruff/format, strict mypy, 9 documentation
  checks, workflow/Docker config checks, current lockfiles and locked runtime
  `pip-audit` pass. Alembic: one head, `0004_schema_integrity`; no model drift.
- Sanitized CI reporting now annotates failed test function and safe traceback
  line, without assertion text, URLs or credentials. Run `48082122175` failed
  both matrix integration gates at `test_unbalanced_posted_ledger_group_fails_at_commit`;
  dependency audit and workflow syntax passed. The PR run `48082136103` on the
  exact same SHA `dd01f184feb64b9eb6d4d0875b2863f768f3f93d` then passed all four
  required jobs (py3.11, py3.12, audit, workflow syntax), including integration,
  unit, and full-suite/coverage steps in both Python jobs. No code change was
  made for this non-reproducing failure. Local CI-equivalent dedicated-database
  migration-module run: 25 passed; `make ci-tests`: 157 integration + 290 unit,
  447 total, 0 skipped, 94.16% coverage. The exact cause of the isolated failed
  run remains unknown; retain this as a transient CI anomaly, not as a fixed
  application defect.
- Docker build/Compose runtime and native Python 3.12 execution remain NOT RUN in
  Arena. Payment orchestration and nightly ledger verification remain deferred;
  no production migration ran and no payment result is fabricated.

## Archived Prompt 01 handover and audit record

The sections below retain Prompt 01's historical evidence and decisions. The
Prompt 01 pull request was not merged by the agent.

- Branch: `arena/73cd857f-mokama-v1`
- Base commit: `288b1d9` (= `origin/main`, the merged Prompt 00 work)
- Pull request: opened against `main`, **not merged by the agent**
- Migration revision: **`0001_idempotency_keys`** (`down_revision = None`)
- Tables created: `idempotency_keys` **only** — infrastructure, not business schema

## Pre-merge audit (2026-12-08) — 5 defects found and corrected

An adversarial review of PR #3 reproduced five defects against real PostgreSQL 16.16
and Redis 6.2.14. Details and reasoning are in `docs/DECISIONS.md` D-01-09..D-01-14.

| # | Severity | Defect |
|---|---|---|
| 1 | **Critical** | `X-Forwarded-For` trusted unconditionally — 12/12 admitted against a limit of 5 on the fail-closed OTP policy. Now gated by `TRUSTED_PROXY_HOPS` (default 0 = ignore the header). |
| 2 | **High** | A committed 4xx was stored and replayed, so a validation error bricked the idempotency key. Now `REPLAYABLE_STATUS = range(200, 400)`. |
| 3 | **High** | `wait_for_completion` reclaimed a stale reservation without committing, producing a false `IDEMPOTENCY_IN_PROGRESS`. |
| 4 | **Medium** | Client `X-Request-ID` accepted any printable string and was reflected into headers, logs and the error body. |
| 5 | **Medium** | CI enforced `mypy app` while the config declared `app, scripts, tests`. |

**Operational note for every future deployment:** `TRUSTED_PROXY_HOPS` must match
the real number of proxies. Leave it at `0` when the process is directly exposed.
Setting it higher than the real hop count makes the *client-controlled* portion of
`X-Forwarded-For` authoritative again — the exact bypass that was just fixed.

## What Prompt 02 inherits (read this before writing a migration)

1. `idempotency_keys` already exists at revision `0001_idempotency_keys`.
   **Do not recreate it.** Prompt 02's first migration sets
   `down_revision = "0001_idempotency_keys"`.
2. `app/db/models/idempotency.py` is the model; `app/db/base.py` holds the shared
   metadata/declarative base. Import new models from `app/db/models/__init__.py`.
3. `tests/integration/test_migrations.py` preserves the Prompt 01 table and
   exercises the complete Prompt 02 inventory, rollback/re-upgrade, and
   `alembic check` drift detection. Do not weaken this test.
4. The registered `future_contract` tests now activate against Prompt 02's
   schema. The canonical durable operation is `payment_operations`; there is no
   `escrow_release_operations` table. Keep operation keys durable independently
   of the HTTP idempotency record.
5. Durable financial keys live in `payment_operations.operation_key`; outbox
   delivery keys live in `outbox_events.event_key`. Prompt 02 does not implement
   payment-provider orchestration.

## Environment actually used
Arena sandbox, Python 3.11.2, PostgreSQL 16.16 (npm embedded, `scripts/sandbox_services.sh`),
Redis 6.2.14 (redislite), 2 vCPU, ~3.9 GB RAM. **No Docker.** Services live in `/tmp`
and must be restarted in a new session.

Start of every session:

```bash
bash scripts/sandbox_services.sh start
bash scripts/sandbox_services.sh status
bash scripts/sandbox_services.sh verify
eval "$(bash scripts/sandbox_services.sh env)"
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.lock
.venv/bin/python -m pip install -e . --no-deps
```

or simply `make sandbox-up` then `make test-sandbox`.

## Commands run and results (raw, this session)

```text
$ make ci-tests            # the three gates CI runs, against real PG 16 + Redis 6.2
--- gate 1: integration suite must execute ---   PASS
--- gate 2: unit tests ---                       PASS
--- gate 3: full suite with coverage floor ---   PASS
TOTAL 1810 137 368 53 91%
Required test coverage of 85% reached. Total coverage: 91.09%
385 passed, 2 skipped in 25.73s

$ .venv/bin/mypy            # declared scope: app, scripts, tests
Success: no issues found in 81 source files

$ .venv/bin/ruff check app tests scripts      -> All checks passed!
$ .venv/bin/ruff format --check app tests scripts -> 80 files already formatted
$ .venv/bin/pip-audit -r requirements.lock    -> No known vulnerabilities found
$ .venv/bin/python scripts/check_docs.py      -> All 9 documentation checks passed
$ .venv/bin/python -m alembic upgrade head    -> 0001_idempotency_keys (head)
$ .venv/bin/python -m alembic downgrade base  -> schema removed completely
$ .venv/bin/python -m alembic check           -> No new upgrade operations detected

--- Prompt 00 figures, kept for history ---
$ .venv/bin/python -m pytest -q --cov=app --cov-fail-under=85
TOTAL 600 62 102 11 89%
Required test coverage of 85% reached. Total coverage: 88.75%
116 passed in 3.56s

$ .venv/bin/python -m pytest -m integration -q     # gate: must RUN, not skip
20 passed, 96 deselected in 2.37s

$ .venv/bin/python -m pytest -m unit -q
96 passed, 20 deselected in 0.82s

$ gh pr checks   # run 48018653166, event=pull_request
dependency audit          pass   18s
py3.11 / lint+types+tests pass   1m16s
py3.12 / lint+types+tests pass   1m06s
workflow syntax           pass

$ .venv/bin/python -m pytest -q --cov=app --cov-report=term-missing
TOTAL 554 62 88%   ... 84 passed in 2.86s

$ .venv/bin/python -m ruff check app tests scripts
All checks passed!

$ .venv/bin/python -m ruff format --check app tests scripts
56 files already formatted

$ .venv/bin/python -m mypy app
Success: no issues found in 40 source files

$ .venv/bin/python scripts/check_docs.py
PASS ... (9 checks) ... All 9 documentation checks passed.

$ .venv/bin/python scripts/validate_docker_config.py
Docker configuration is syntactically consistent.
NOTE: `docker build` and `docker compose up` are NOT run here (no Docker in Arena).

$ .venv/bin/python scripts/validate_ci_workflow.py
CI workflow structure is valid.
NOTE: this does not prove the workflow runs green on GitHub.

$ .venv/bin/python scripts/build_lock.py --check
(exit 0)

$ .venv/bin/python -m pip_audit -r requirements.lock --progress-spinner off
No known vulnerabilities found
$ .venv/bin/python -m pip_audit -r requirements-dev.lock --progress-spinner off
No known vulnerabilities found

$ .venv/bin/python scripts/check_test_environment.py --require-services
PASS isolated test database: mokama_test
PASS isolated Redis namespace: db 1
PASS postgres: PostgreSQL 16.16, 4/4 extensions
PASS redis: Redis 6.2.14 db=1

$ bash scripts/sandbox_services.sh verify
PostgreSQL server_version_num=160016
mokama_dev: four extensions present
mokama_test: four extensions present
redis_version:6.2.14
Redis round trip and DB isolation passed.
```

Live HTTP checks against a real uvicorn process: `/healthz` 200, `/readyz` 200
(database `PostgreSQL 16 reachable, 4 extensions present`, Redis
`Redis 6.2.14 reachable`), `/nope` 404 with the standard envelope; a second
instance with Redis pointing at a closed port returned `/healthz` 200 and
`/readyz` 503.

## Changed files

```text
.gitignore                                   rewritten (env, uploads, caches)
.pre-commit-config.yaml                      new
.github/workflows/ci.yml                     new
.env.example                                 new
Makefile                                     new
README.md                                    new
alembic.ini                                  new
docker-compose.yml                           new
docker/Dockerfile                            new
docker/postgres/init/001-extensions.sql      new
docker/postgres/init/002-test-database.sql   new
pyproject.toml                               new
requirements.lock                            new (50 pinned packages)
requirements-dev.lock                        new (111 pinned packages)
app/__init__.py                              new
app/main.py                                  new
app/api/{__init__,health}.py                 new
app/core/{__init__,config,db,deps,errors,logging,redis,request_context,testguards}.py  new
app/modules/<17 packages>/__init__.py        new (documented placeholders)
app/workers/{__init__,arq_app,scheduler_loop,outbox_publisher}.py  new
app/db/{__init__,models/__init__,seeds/__init__}.py  new
app/db/migrations/{__init__,env}.py, script.py.mako   new
tests/{__init__,conftest,support}.py         new
tests/unit/{test_config_safeguards,test_test_guards,test_worker_placeholders,test_project_checks}.py  new
tests/integration/test_health_endpoints.py   new
tests/factories/__init__.py                  new
scripts/{build_lock,check_docs,check_test_environment,validate_ci_workflow,validate_docker_config}.py  new
docs/DECISIONS.md                            +15 Prompt 00 decisions
docs/CHANGELOG.md                            Prompt 00 entry
docs/PROGRESS.md                             Prompt 00 = SANDBOX_VERIFIED + evidence
docs/HANDOVER.md                             this file
```

Unchanged on purpose: `docs/CAPABILITY_REPORT.md` (historical evidence),
`scripts/sandbox_services.sh` (worked unchanged), `scripts/rebuild_guide.py`
(supplied generator, kept byte-identical), all `docs/guide/*` and
`docs/prompts/*` (canonical requirements).

## Open issues and limitations

1. **Prompt 01 CI is green** on the final SHA `d0e19f3`: both workflow runs
   (`pull_request` 48034953335 and `push` 48034921446) completed `success` with
   dependency audit, workflow syntax, py3.11 and py3.12 all passing. Prompt 00's run 48018653166 (py3.11, py3.12, audit, workflow syntax) was
   green and is kept for history.
   Two defects were caught by CI and fixed: an environment-dependent
   configuration test, and a lockfile check that required the running interpreter
   to match the lock header. Log *blob* download is blocked by this sandbox's
   network allowlist, so failing steps were identified from the job step list and
   annotations rather than the raw log; the pass/fail conclusions above come from
   the GitHub API and are real.
2. **Docker unverified.** Dockerfile and compose are consistency-checked, never
   built. `docker build` and `docker compose up` are outstanding on the owner's
   machine or CI.
3. **Coverage floor enforced**: `--cov-fail-under=85` in CI and in `make
   coverage`; measured 91.09%. `app/db/migrations/env.py` is omitted because
   Alembic executes it in a subprocess — the migrations are covered instead by
   `tests/integration/test_migrations.py`.
4. **Scheduler/worker/outbox are placeholders** and report `not_implemented`.
   They must not be described as working background processing.
5. **Redis-py is 5.3.1** because ARQ 0.28 requires `redis<6` (D-00-02). Server
   compatibility is still 6.2 and 7.
6. **Python 3.12 not executed here.** Compatibility is enforced by the CI matrix
   and by avoiding 3.12-only syntax; the sandbox only has 3.11.2.
7. **Provider, legal and language gates unchanged** (Part M9). No real SMS,
   payment or AI provider is reachable or approved.
8. **Hindi and Odia catalogues are machine-generated and NOT human-reviewed.**
   This is stated in `docs/DECISIONS.md`, in the catalogue files and in the i18n
   tests. They must be reviewed by a native speaker before any launch.
9. **`TRUSTED_PROXY_HOPS` must be set by the deployment.** It defaults to `0`
   (ignore `X-Forwarded-For`), which is correct for a directly exposed process and
   wrong only if a proxy is fronting the app *and* the value is left at 0 (all
   clients then share one counter). It must never exceed the real hop count.
10. **Redis 7 was not executed here** — only Redis 6.2.14 is available in this
   sandbox. The Lua uses only commands present in both, and the scripts avoid
   7-only flags; CI does not cover a Redis 7 service either.
11. **`docker build` / `compose up` NOT RUN** (no Docker in Arena) and **production
    deployment NOT VERIFIED** at any point in this session.

## Blockers
None for Prompt 01. The pull request awaits owner review; the agent must not
merge it.

## Prompt 01 historical next-task note (superseded)
The following Prompt 01 handover note is historical. Prompt 02 is now active under
the current session scope above; continue its verification only. Do not merge the
Prompt 02 PR or begin Prompt 03.

## Pre-merge review (2026-12-08)

A focused source review of PR #2 was performed at head `ab1479c`. Method: read
the code, then attack it - bypass probes for production configuration (casing,
whitespace, default values, env-var vs constructor paths), connection-pool and
leak instrumentation, credential/topology leak probes against `/readyz` and the
500 handler, isolation-guard probes with remote and production-shaped URLs,
lockfile rebuild-and-diff, ARQ/redis-py metadata verification, artefact and
secret scans, and `git diff --check`.

Five defects were found; all are fixed in this PR with tests (see
`docs/DECISIONS.md` D-00-16..D-00-20 and `docs/PROGRESS.md`):

1. `/readyz` leaked internal host:port via driver errors (High).
2. `ALLOWED_ORIGINS=[" * "]` bypassed the wildcard safeguard (Medium).
3. `-m unit` never selected integration files, so an all-skipped run passed (High).
4. No coverage floor (Medium).
5. Unused async-generator fixture (Low).

Totals after the fixes: **116 tests (96 unit, 20 integration)**, coverage
88.75%, ruff/ruff-format/mypy clean, docs/Docker/CI validators pass.

### Evidence that could NOT be obtained in this environment (BLOCKED)

* **CI log bodies and uploaded artefacts.** `gh run view --log`,
  `gh api .../logs` and `gh run download` all fail with `EOF`: the storage hosts
  (`results-receiver.actions.githubusercontent.com`,
  `productionresultssa*.blob.core.windows.net`) are outside the sandbox network
  allowlist. Job *conclusions*, *step lists* and *annotations* via the GitHub API
  do work, which is how CI status was established. The JUnit XML that would prove
  the CI-side test counts is therefore not readable from here; the counts reported
  above are from the equivalent local run, and the new `-m integration` gate makes
  a skipped integration suite a failing check rather than an assumption.
* **Docker build / compose up**, MinIO contract, load/chaos/restore drills, and
  any production or staging deployment: no Docker in Arena, external by design.

## Prompt 01 final audit — closing state

Verdict **MERGE RECOMMENDED**, PR #3 left open and unmerged by instruction.
Full evidence: `docs/AUDIT_REPORT_PROMPT_01.md`.

For the Prompt 02 session:

- Start from `origin/main` **after** PR #3 merges if it has merged; otherwise branch
  from the PR head. Do not rebuild `idempotency_keys`.
- Add a revision with `down_revision = "0001_idempotency_keys"`. The migration suite
  (`tests/integration/test_migrations.py`, 11 tests) asserts that revision's own
  contents and runs in its own database, so a chained revision does not conflict
  with it.
- Reuse `app/core/{uow,idempotency,ratelimit,pagination,i18n}.py` rather than
  reimplementing. Three behaviours are load-bearing and easy to regress:
  the UoW commits exactly once (proven with a `commit` event counter), idempotent
  replay covers only `2xx`/`3xx`, and the rate-limit window is computed from Redis
  `TIME`, never from the application clock.
- Test isolation rules learned the hard way here: never `FLUSHDB` the shared Redis
  database, never `downgrade base` against the shared PostgreSQL database, and never
  assert a literal against a random uuid (D-01-16 … D-01-18).
- The provider-call guard is an in-process helper, **not** a network sandbox:
  adapters must call it at entry.
