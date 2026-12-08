# Session handover

Status: **Prompt 00 IMPLEMENTED, SANDBOX_VERIFIED and CI_VERIFIED**, plus the
pre-merge review corrections (5 defects fixed, tests added). Prompt 01 has NOT
started and PR #2 has NOT been merged.

## Last task
Prompt 00 — project bootstrap, per owner-approved plan and the corrections in the
Prompt 00 brief (liveness/readiness separation, honest background reporting,
production safeguards, test isolation guards, automated sandbox targets).

- Branch: `arena/73cd857f-mokama-v1`
- Base commit: `fe05e2991377d7769c2587d69415c38841f40911` (= `origin/main` at session start)
- Pull request: opened against `main`, not merged by the agent (see PR link in the session report)
- Migration revision: **none** — the schema and the first Alembic revision are Prompt 02
- Migrations applied: `alembic upgrade head` exits 0 as a no-op on `mokama_test`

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

1. **CI is green** (run 48018653166: py3.11, py3.12, audit, workflow syntax).
   Two defects were caught by CI and fixed: an environment-dependent
   configuration test, and a lockfile check that required the running interpreter
   to match the lock header. Log *blob* download is blocked by this sandbox's
   network allowlist, so failing steps were identified from the job step list and
   annotations rather than the raw log; the pass/fail conclusions above come from
   the GitHub API and are real.
2. **Docker unverified.** Dockerfile and compose are consistency-checked, never
   built. `docker build` and `docker compose up` are outstanding on the owner's
   machine or CI.
3. **No coverage gate in CI yet.** Local coverage is 88%; Part K3 requires 85%
   for services and 100% of state-transition tables. Enforcing thresholds belongs
   with the modules that create them.
4. **Scheduler/worker/outbox are placeholders** and report `not_implemented`.
   They must not be described as working background processing.
5. **Redis-py is 5.3.1** because ARQ 0.28 requires `redis<6` (D-00-02). Server
   compatibility is still 6.2 and 7.
6. **Python 3.12 not executed here.** Compatibility is enforced by the CI matrix
   and by avoiding 3.12-only syntax; the sandbox only has 3.11.2.
7. **Provider, legal and language gates unchanged** (Part M9). No real SMS,
   payment or AI provider is reachable or approved.

## Blockers
None for Prompt 00. Prompt 01 is unblocked once this PR is reviewed:
it owns the rest of `app/core/*` (clock, unit of work, idempotency, rate limit,
masking, i18n, pagination) and the complete Part C5 variable matrix.

## Next task
Await owner review of this PR. Do not start Prompt 01 in this session.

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
