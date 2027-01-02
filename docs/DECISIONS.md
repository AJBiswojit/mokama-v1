# Decisions and assumptions

- 2026-12-07: Build environment is the Arena sandbox (Workflow A). Evidence: docs/CAPABILITY_REPORT.md.
- 2026-12-07: Python target is 3.11+ (3.12 in CI and production) because the sandbox has 3.11.2.
- 2026-12-07: Code must work on Redis 6.2 and 7 (sandbox has 6.2.14).
- 2026-12-07: No Docker in the sandbox: tests read DATABASE_URL and REDIS_URL; services start with scripts/sandbox_services.sh.
- 2026-12-07: Storage has two adapters (S3 and local filesystem); tests use local filesystem.
- 2026-12-07: Escrow design is kept; real payment provider is chosen after the build; mock provider first.

(Add every new assumption below.)

## D-04-01 — Lost-phone recovery is pending-only without an approval principal

No existing authenticated support/review role or evidence workflow is available.
The public recovery endpoints may create a request and verify control of the new
number, but they never approve it, change the account phone, or revoke sessions.
The 24-hour `not_before` is only a minimum cooldown, not approval. Requests expire
after seven days; approval, old-number notice and final mutation remain deferred
to the owning support/identity-review workflow. Synthetic evidence text is not
independently validated, so it is not sufficient proof by itself.

## D-04-02 — Provider adapter tests are synthetic, not delivery evidence

Turnstile HTTP behavior is tested with a deterministic mock transport. No
production CAPTCHA secret or SMS supplier credentials are available in Arena.
A successful supplier response means accepted for delivery only, never handset
delivery. Production enablement requires deployment-owned credentials,
monitoring and verified delivery/notice workflows.

## D-04-03 — Deferred recovery ownership

Prompt 05 owns account/profile identity-review records and the user-facing
review lifecycle; Prompt 06 owns the authenticated support/admin reviewer,
approval authority, permissions and audit trail. The final phone mutation must
be performed only by that reviewed, audited workflow. Prompt 07 owns queued
notification delivery (including old-phone notice) through its outbox/channel
system. Prompt 23 owns production SMS sender/template provisioning, provider
outage runbooks and launch checks; production CAPTCHA credentials/integration
must likewise be supplied and exercised by deployment. Arena's missing Docker
runtime is an environment limitation; deployment image execution belongs to
Prompt 23. No future admin or notification module is implemented in Prompt 04.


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
boto3 1.44.20, python-multipart 0.0.34; dev: pytest 9.2.0, pytest-asyncio 1.5.0,
pytest-cov 7.1.0, factory-boy 3.3.3, freezegun 1.5.5, ruff 0.17.6, mypy 2.4.1,
pip-audit 2.10.1, locust 2.48.0. (`orjson 3.13.0` was also resolved here and was
removed by D-SEC-01 in V3.1; the list above is the state after that hotfix.)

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

## Prompt 01 — Core platform

### D-01-01 — `idempotency_keys` is infrastructure, not business schema
Prompt 02 owns the business schema; Prompt 01 owns the *machinery* every later
prompt depends on. `app/db/migrations/versions/0001_idempotency_keys.py` is
therefore the only migration this prompt ships, and it creates exactly one table.
`tests/integration/test_migrations.py::test_upgrade_creates_only_the_infrastructure_table`
asserts that the set of tables in a fresh database is a subset of
`{idempotency_keys, alembic_version}`, so a business table cannot be smuggled into
01 unnoticed.

**Ownership contract for Prompt 02 (and later):** `idempotency_keys` already
exists at revision `0001_idempotency_keys` and must **not** be recreated,
re-declared or given a second migration. Prompt 02's first migration sets
`down_revision = "0001_idempotency_keys"`. If Prompt 02 needs new columns on it,
it adds a new revision that alters the table — never a fresh `CREATE TABLE`.

### D-01-02 — Two kinds of idempotency key, with different lifetimes
The HTTP `Idempotency-Key` header protects a *request* and expires (default 24 h,
`IDEMPOTENCY_TTL_SECONDS`). A financial operation key protects *money* and never
expires. They are deliberately independent: expiring the HTTP record must never
allow a second payment. `app/core/idempotency.py::describe_durable_key_contract`
records the contract; `DURABLE_OPERATION_TABLES` names the three tables later
prompts own (`payment_operations`, `escrow_release_operations`, `outbox_events`).
`tests/integration/test_durable_key_contract.py` holds the production contract
tests, registered under the `future_contract` marker: they **skip** now (the
tables do not exist) and must be un-skipped when those prompts land.
`tests/integration/test_idempotency_postgres.py::test_expired_http_key_frees_replay_but_not_the_operation`
demonstrates the guarantee today using an explicitly test-only scratch table,
which is created and dropped inside the test.

### D-01-03 — Reservations are fenced, not just locked
`IdempotencyStore.reserve` inserts (or reclaims) in a single statement so two
concurrent identical requests cannot both win. A reservation carries an
`owner_token` (fencing generation) and a lease. `complete`/`release` validate the
token under `SELECT ... FOR UPDATE`; a stale owner that was reclaimed reports
`False` and cannot write a response or delete the reclaiming owner's row. An
active reservation produces `IDEMPOTENCY_IN_PROGRESS` with `Retry-After`; the
business mutation and the stored replay response commit in the same transaction.
Replay records never carry `Set-Cookie`, `Authorization`, passwords, OTPs or
tokens: the response classes eligible for replay are documented on
`EndpointResult` and enforced by the store's header filter.
The reclaim path uses `synchronize_session=False` + `.returning(attempt)`; reading
an ORM attribute after a mutating `update()` yields the *post*-update value and
silently produced an off-by-one generation.

### D-01-04 — Rate limiting slides a window and fails closed
`app/core/redis.py` implements a sliding window in Lua (ZSET + expiry on the
members and on the key), so it is accurate across instances, keeps bounded
memory, reports a correct `Retry-After`, and behaves identically on Redis 6.2 and
7. A fixed-window counter was rejected: it admits up to 2× the limit across a
window boundary. Default policy 60 req/min; `otp_request` (5/300 s) and `login`
(10/300 s) are fail-closed; only `public_read` may degrade, and only when both the
policy *and* `RATELIMIT_FAIL_CLOSED` opt out. Outages return HTTP 503
`RATE_LIMIT_UNAVAILABLE` rather than silently allowing traffic. Payment webhooks
and durable financial recovery must never rely on Redis alone (recorded for
Prompts 13–14). Keys are `{ns}:rl:{policy}:{sha256[:32]}` — never a raw phone
number or token.
A regression found while building the dependency: `RateLimiter.check` passed a
deterministic ZSET member, so every request updated one entry and the limit never
fired. The member must be unique per call; `test_counter_grows_with_each_request`
pins this.

### D-01-05 — Errors carry a correlation id from every layer
`ServerErrorMiddleware` sits outside every `BaseHTTPMiddleware`, so an unhandled
exception lost the `request_id` ContextVar and the response headers. Error
responses now stamp `X-Request-ID` themselves (`app/core/errors.py::_error_headers`)
and read the id from the raw ASGI scope when the ContextVar is gone
(`request_id_for_error`). The id is *pinned on the ASGI scope* on first
resolution: without the pin, the body and the header were computed in separate
calls and disagreed, breaking 500 correlation.

### D-01-06 — Log redaction is key-based *and* label-based
Redaction now covers nested structures, URLs/query strings, exception payloads,
authorisation headers, passwords, OTPs, tokens and phone numbers. Two leaks were
found by tests rather than by review: `dict_tracebacks` emitted frame *locals*
(plaintext secrets), and stdlib-formatted messages such as
`"login failed for %s with password hunter2"` bypassed key-based masking because
the secret was in the *value*, not under a sensitive key. Fixes: strip
`locals`/`pre_context`/`post_context` from tracebacks and scrub `exc_value`/
`exc_message`/`message` recursively; run an inline `label=value` scrub over
strings. Ordering matters — phone masking and `redact_diagnostic` run *before*
the inline scrub, because the inline scrub consumed the IP that the topology
scrubber needs.

### D-01-07 — `mypy` scope is the configured scope
`pyproject.toml` declared `files = ["app", "scripts", "tests"]` with
`strict = true`, but CI ran `mypy app` only, so 25 errors accumulated in tests
and scripts. All are fixed and the gate is unchanged (`mypy app`); the full scope
is now clean too (81 files). PyYAML ships no stub package, so a narrow override
disables `import-untyped` for `yaml` and for the two un-packaged scripts rather
than adding `types-PyYAML` — keeping the locked dependency set unchanged.

### D-01-08 — Documentation and analysis are not test fixtures
`app/db/migrations/env.py` is executed by the Alembic CLI in a subprocess and can
never be imported by pytest, so it is omitted from coverage rather than reported
as a permanent 0%. The migrations themselves *are* exercised:
`tests/integration/test_migrations.py` runs `upgrade`/`downgrade`/`check` through
the real CLI against `mokama_test`, and the suite's `conftest.py` applies
`upgrade head` before integration tests run.

## Prompt 01 — pre-merge audit corrections (2026-12-08)

The review found five defects that the original suite did not detect. Each is
recorded here because the *reason* it was missed matters more than the patch.

### D-01-09 — Only 2xx/3xx responses are replay-eligible
`REPLAYABLE_STATUS` was `range(200, 500)`, so a committed 4xx was stored as the
replayable result of the key. A client that received a validation error would fix
its payload and retry with the same key — the natural recovery — and the stored
400 was replayed forever, while a changed body produced `409 IDEMPOTENCY_KEY_REUSED`
against that stored hash. The key became a dead end after any error.
Now `range(200, 400)`: an error result is not stored, the reservation is released
inside the same transaction, the error is returned unchanged, and the retry
executes. Verified before the fix (`first 400 -> retry 400, executed once`) and
after (`first 400 -> retry 201, executed twice`).
The constant was also defined **twice** in the module; the second definition
shadowed the first, which made the initial fix silently ineffective. Both the
duplicate and the range are covered by
`test_replayable_status_excludes_error_classes`.

### D-01-10 — Reservation takeover must be committed before it is classified
`wait_for_completion` called `reserve` (which reclaims an expired lease with an
`UPDATE`) and then classified the outcome *without committing*. The reclaim was
rolled back when the session closed, so the row stayed `in_progress`; the loop
re-read it, saw `IN_PROGRESS` again, spun to its deadline and the caller received
`IDEMPOTENCY_IN_PROGRESS` although nobody was working. Worse, when the wait *did*
acquire the reservation it returned while still owning it — a reservation nobody
would ever commit.
Now the reservation is committed before classification, and a takeover acquired by
the waiter is released so the caller's own acquire path runs.
Covered by `test_abandoned_reservation_is_reclaimed_and_executed`.

### D-01-11 — `X-Forwarded-For` is trusted only up to `TRUSTED_PROXY_HOPS`
`client_ip` returned the **left-most** `X-Forwarded-For` entry unconditionally, on
the assumption that "the deployment places a proxy in front". Nothing enforced
that assumption, and the value is entirely client-controlled. Rotating it gave a
fresh counter per request: **12 of 12 requests were admitted against a limit of 5**
on the fail-closed `otp_request` policy. Every address-scoped limit — OTP
delivery, login, and the default — was bypassable.
`TRUSTED_PROXY_HOPS` (default `0`, i.e. no proxy, ignore the header) now gates it.
The client address is the Nth entry counted from the **right**, because everything
to its left was supplied by the client. An under-length chain falls back to the
socket peer rather than trusting a shorter, attacker-chosen value. `X-Real-IP` is
never consulted. After the fix the same probe admits 5 of 12.
Covered by three tests in `tests/integration/test_ratelimit_dependency.py`.

### D-01-12 — Client-supplied request ids are validated, not just printed
`_sanitise_request_id` accepted any printable string up to 128 characters. That id
is echoed in the response header *and* written into every log line for the
request, so `X-Request-ID: <script>alert(1)</script>` was reflected verbatim into
the header, the JSON logs and the 400 body — log injection and a reflected-XSS
primitive for any downstream log viewer. The charset is now
`[A-Za-z0-9-_.:/+=@]`; anything else is replaced by a generated id (never rejected
with an error: a bad trace header must not fail a request). Legitimate trace ids
such as `trace-7f3a:1.2` are preserved.

### D-01-13 — CI now runs the mypy scope the config declares
`pyproject.toml` declared `files = ["app", "scripts", "tests"]` with
`strict = true`, but both CI and `make typecheck` ran `mypy app`. Twenty-five
errors were hiding outside `app/`. The gate now runs `mypy` (no path argument) so
the declared scope is the enforced scope; no mypy setting was weakened to achieve
it.

### D-01-14 — Leaked scratch tables are reported as leaks
`test_migrations.py` asserted the schema was a subset of
`{idempotency_keys, alembic_version}`. A test-only probe table leaked by another
module therefore failed with "Prompt 01 created tables it does not own", which is
the wrong diagnosis. Scratch prefixes (`probe_`, `audit_`, `test_`, `tmp_`) are now
split out and reported separately, so a leaked fixture and a runaway migration are
distinguishable. This was found twice during the audit: once from a product test
and once from the auditor's own probe.

### D-01-15 — Workflow exception: the Prompt 00 branch was reused for Prompt 01
The Prompt 01 brief required a **fresh** Arena branch based on updated
`origin/main`. The session instead ran on `arena/73cd857f-mokama-v1`, the branch
Prompt 00 was delivered from. Arena fixes the branch for a session, and the branch
had already been merged as PR #2 (merge commit `288b1d9`), so a new branch could
not be created without abandoning the session's branch.

Consequences, verified rather than assumed:

- **No content divergence.** `git diff 288b1d9 14cb54f` is empty: the merge commit
  introduced no changes, so the reviewed head and the branch base contain the same
  tree. `git diff origin/main..HEAD` is therefore exactly Prompt 01's 47 files and
  nothing from Prompt 00.
- **`origin/main` is not a git ancestor of HEAD**, because the branch was not
  rebased onto the merge commit. This is a cosmetic history difference, and it is
  recorded here so a future reviewer does not read it as a missing baseline.
- History was **not rewritten** to correct it: the PR is already published and
  reviewed, and rewriting a pushed branch would invalidate the review.

Corrective action for later prompts: start each prompt on a fresh Arena branch cut
from the then-current `origin/main`, so this exception is not repeated.

### D-01-16 — Migration tests own a scratch database
`test_migrations.py` previously ran `alembic downgrade base` against the shared
test database. That drops every table, so any other process using the same
database sees its schema disappear mid-run - and CI did exactly that: the
`py3.12` leg of the `push` run failed while the `py3.12` leg of the `pull_request`
run was executing against the same services.

The migration module now creates, migrates and drops its own database
(`mokama_migrations_test`, module-scoped, so one `CREATE DATABASE` per run). The
name deliberately satisfies `app.core.testguards` (`*_test`), which is also proof
that the guard covers dynamically created databases: the first name chosen
(`mokama_test_migrations`) was rejected by it.

Isolation is **best-effort, never a skip**: when the role lacks `CREATEDB` the
module runs serially against the shared database and logs
`migration_scratch_database_unavailable`. An earlier attempt to `pytest.skip` in
that branch made CI fail deterministically - the integration gate requires the
migration tests to *execute*, and eleven tests silently disappeared. The local
role was a superuser, so the fallback never triggered here until the suite was
re-run as `mokama NOSUPERUSER`.

Verified by running the full suite six times sequentially (6/6 green), as a
superuser and as a non-superuser, and by reviewing the failure signature. The remaining cross-process sensitivity is
inherent and recorded in the handover: tests in
`test_idempotency_postgres.py` and `test_ratelimit_redis.py` use fixed keys and
truncate shared tables, so they assume one pytest process per database - which is
what GitHub Actions provides (each matrix leg gets its own runner and its own
service containers). Deliberately sharing one database between two full suites
does fail; that is a fixture-hygiene property, not a product defect, and it is
out of scope to rewrite every test's key strategy for a configuration the pipeline
never exercises.

### D-01-17 — Redis test isolation: unique namespaces, never `FLUSHDB`

Both rate-limit integration modules wiped logical db 1 on setup and teardown.
`FLUSHDB` operates on the whole database, so any other process using the test
namespace - a second pytest run on the same machine, a leftover client - loses its
counters mid-test, which surfaces as a random failure in whichever test happened to
be running. Arena CI evidence: identical code passed twice and failed once, on a
documentation-only commit, with every matrix leg on a separate runner, and no
reproduction in 15 local gate runs.

Isolation is now a unique namespace per key (`t-<hex>`) and a unique policy name
and caller scope where the limiter builds the key itself. Nothing is flushed, so
the tests are also order-independent and safe to run concurrently against one
Redis. Two tests that relied on the flush for a clean slate now generate unique
names instead; one of them (`test_enforce_raises_rated_limited_with_headers`) had
a fixed 60-second policy name and would otherwise start a rerun with the budget
already spent.

### D-01-18 — Validation-error inputs are redacted before they reach a log

Pydantic records the **raw submitted value** in every error record
(``{"type", "loc", "msg", "input"}``), and ``str(ValidationError)`` embeds it as
``input_value=...``. The HTTP body was already safe - ``_jsonable_errors`` emits
only ``loc``/``type``/``msg`` - but a logger receiving ``exc`` or ``exc.errors()``
would have written a password or OTP to disk in clear text.

``redact_value`` now replaces ``input``/``ctx`` **only inside a validation-error
record** (a dict carrying ``loc``, ``msg`` and ``type``). Scoping the rule to that
shape matters: keying on the name alone would redact ordinary payloads that happen
to use an ``input`` field. `loc`, `type` and `msg` are preserved, so support can
still see which field failed and why.

### D-01-19 — Translation placeholders are part of the i18n contract

The key sets of `en`/`hi`/`or` were already enforced as identical, but nothing
checked the *placeholders inside* each message. A translation that drops `{count}`
ships a sentence with a hole in it, and one that invents `{n}` raises at format
time, in that language only - the hardest place to notice.

The catalogue check now compares the placeholder set per key. No shipped message
uses a placeholder yet, so a second test pins the comparison itself against a
synthetic catalogue pair; without it the first test would pass even if the
comparison were broken. The `hi`/`or` strings remain machine-generated and are
still marked **not human-reviewed**.

### D-01-20 — A non-replayable result must roll back the business transaction

`IdempotencyContext.execute` treats a `2xx`/`3xx` result as replayable and stores
it. Any other status is *not* stored, and the reservation is released so the client
can retry the same key. The release used to be issued **inside** the business
transaction, which commits on block exit — so if the use case had already written
its rows before returning the error, those writes were committed while the key
became re-executable, and a retry applied the side effect twice.

Reproduced with a real `INSERT`: a returned `422` left **1 committed business row**
and no reservation. The transaction is now rolled back explicitly and the release
happens afterwards in its own transaction, so the invariant is: *a failed response
leaves no committed mutation, and the key is free.* Verified by
`test_a_returned_failure_does_not_commit_the_business_write`, which fails against
the old code and passes now, plus
`test_a_returned_failure_is_not_replayed_as_a_success`.

### D-01-21 — The migration suite requires a dedicated database, with no shared fallback

An earlier version of the fixture fell back to the shared test database when the
role could not create one. That fallback is unsafe and has been removed. Measured:
while the migration module ran against `mokama_test`, a second process reading
`idempotency_keys` failed **110 of 504** queries with `ProgrammingError`, because
`downgrade base` dropped the table underneath it. With the dedicated database the
same experiment reports **0 failures in 466** queries.

The fixture now fails loudly with an actionable message when no isolated database
is available. Two ways to provide one:

1. `MIGRATION_TEST_DATABASE_URL` — a dedicated empty database (what CI uses, via
   the new "Create the dedicated migration test database" step). Used as-is.
2. `CREATEDB` for the test role — the fixture creates and drops
   `mokama_migrations_test` itself.

Making the database the same role owns matters: a database created by a different
admin role produces `permission denied for table alembic_version`, so the helper
sets `OWNER` to the URL's user.

### D-01-22 — The service versions CI runs against are asserted at runtime

`ci.yml` used floating tags (`postgres:16`, `redis:7`) and nothing checked what
they resolved to, so "CI runs Redis 7" was a claim about a YAML string. A new step,
`scripts/assert_service_versions.py --expect-redis-major 7`, connects to both
services and fails the job unless PostgreSQL is major 16 and Redis is major 7.
Locally the same script accepts 6.2 (the sandbox service) and can be told to expect
a specific major.

Redis 7.4.2 was also built from source in this sandbox — Docker Hub is unreachable
from here, so the image itself cannot be inspected — and the full suite runs 431
passed / 2 skipped against it, matching 6.2.14 exactly.

## Prompt 02 — formal owner-approved V3 decisions (2026-12-08)

The owner formally approved these ten product policies for V3. They are binding
schema constraints and later service contracts, not assumptions made by the
implementation:

1. Dual payment architecture: `ESCROW` and `RECORD_ONLY`; payment mode is fixed
   for each booking.
2. Worker commission is zero during the initial pilot.
3. No Honour Score penalty for rejecting or missing unanswered job requests.
4. Employers cannot unilaterally reduce earned wages.
5. Partial external payments are supported; paid amounts, outstanding wages and
   payment confirmations are represented separately.
6. Historical booking assignments are preserved when workers are replaced.
7. Overnight shifts are excluded from the initial release. Job/work services must
   reject an end clock-time that is not later than its start and reject hourly
   work crossing the local calendar date, using the job's persisted timezone;
   Prompt 02 does not encode these comparisons as row CHECKs.
8. Worker availability expires 24 hours after `available_updated_at` unless
   refreshed. This is separate from the accepted assignment's immutable
   `booking_deadline`, which is the funding deadline; services enforce both clocks.
9. Durable payment, release and refund operation identifiers do not expire with
   HTTP idempotency keys.
10. Initial launch is controlled in one district of Odisha; the district is not
    specified here and must not be guessed or hard-coded by Prompt 02.

The owner also approved these Prompt 02 schema resolutions: use generic
`payment_operations` as the canonical durable financial-operation table; do not
create the duplicate legacy `escrow_release_operations`; use immutable
`booking_assignments` and active `booking_reservations`; implement database
ledger protections now and defer nightly verifier execution to later prompts;
omit optional pincodes unless an existing approved specification requires them;
and keep all business service logic outside Prompt 02. Part M takes precedence
where it conflicts with legacy Parts D, E or F.

### Prompt 02 implementation resolutions

- Migration `0002_postgresql_extensions` descends directly from
  `0001_idempotency_keys`; `0001` remains byte-for-byte owned by Prompt 01.
  Prompt 02 currently has one linear head and uses frozen literal DDL in its
  schema revision rather than importing live models/enums.
- `mokama_app` is the non-owner LOGIN role (`NOINHERIT`, no superuser/database
  creation/role creation/replication/RLS bypass privileges). Deployment sets its
  password out of band. The migration database owner remains responsible for
  DDL. Database-scoped downgrade revokes privileges and never drops the global
  role.
- Runtime receives CRUD only for ordinary mutable records; protected audit,
  trust, payment-event and work/job history receive SELECT/INSERT only. No app
  role receives TRUNCATE or schema DDL. `PUBLIC` grants are reviewed and revoked
  on the protected schema objects; runtime role membership is checked in tests.
- Ledger group/entry integrity uses deferred constraint triggers at commit to
  require a posted group be non-empty, balanced and timestamped. Entries are
  append-only, draft-only inserts are serialized by locking their group, and
  posted groups are immutable. Corrections are compensating entries. This is not
  a normal CHECK constraint and does not claim a nightly verifier is implemented.
- Accepted assignment terms, parties, payment mode and provider snapshot are
  immutable in the database; assignment status remains mutable for its lifecycle.
  Escrow tranche amount, work-unit link and fee terms are immutable while
  lifecycle/settlement counters remain mutable. Provider confirmations are never
  synthesized by schema defaults.
- Active reservations use finite half-open ranges and a partial GiST exclusion;
  adjacency is allowed, inactive reservations do not block, and the database
  rejects overlapping concurrent inserts. Job-local timezone is stored for
  later service validation; no launch district is encoded.
- Optional pincode fields remain only where Part D explicitly specifies them
  (worker/employer/job address and block hint); no optional `pincodes` reference
  table is introduced. Payment-service orchestration and nightly ledger
  verification remain deferred.

## Prompt 03 — reference data decisions (2026-12-08)

Owner approval: "PROMPT 03 APPROVED IMPLEMENTATION", with D1–D8 as recorded
below. These decisions are binding for Prompt 03 and later prompts.

### D-03-01 — Translations are nullable and carry an honest review status (D1)

Hindi and Odia names are nullable on `states`, `districts`, `blocks`, `trades`
and `employer_categories`. English (`name_en`) stays required. Each language has
`name_hi_review` / `name_or_review` with the values `missing`, `unreviewed` and
`reviewed`. A CHECK forbids a missing translation being marked reviewed. Text
that already existed before 0005 is marked `unreviewed`, because nothing in the
repository verified it. Machine translations are therefore never reviewed.

### D-03-02 — External codes are namespaced and never mixed (D1, D2)

`lgd_code` (states, districts, blocks) and `census_2011_code` (states, districts)
are separate columns, each digits-only and unique. Census sub-districts are never
stored as blocks. Pincodes are deferred (D-03-09), so no pincode column is
accepted by the importer.

### D-03-03 — The runtime role is read-only for reference data and settings (D1, D4)

`mokama_app` keeps SELECT and loses INSERT, UPDATE, DELETE and TRUNCATE on the
five localised tables and `settings`. Writes happen only through the operator
commands, which run on the migration or seed connection. The downgrade restores
the 0004 grants.

### D-03-04 — Downgrade refuses rather than discarding information (D1)

Migration 0005 downgrade raises SQLSTATE 55000 if any row holds a NULL
translation, a review record, an inactive row, a non-zero sort order or an
external code. Restoring the 0004 shape would require a decision the migration
cannot make for the operator, so it never invents a translation and never drops
data silently. Downgrade tests run on fresh, guarded databases.

### D-03-05 — LGD is canonical geography (D2)

The importer matches by LGD code first. A natural-key fallback (state, parent,
name) is used only when it is unambiguous and no external identity conflicts.
Parents are never moved. Absent rows are counted, never deleted. Reviewed
translations are never overwritten (counted as `preserved`). An English name
correction is applied to an identity-matched row, and the UUID is kept.

### D-03-06 — Geography is validated in full before the first write (D2)

`load_dataset` checks the manifest (version, identifier system, checksums, record
counts, bare file names), exact headers, NFC-normalised names without control
characters, digit-only codes, state-code shape, name length, duplicate codes and
names, unknown parents and parent–state mismatches. Any problem rejects the run
with exit status 1, and nothing is written. Problems are reported together.

### D-03-07 — Production geography is incomplete until verified data is imported (D2)

No authoritative Odisha dataset is in this repository. The LGD download portal
is CAPTCHA-gated and the sandbox allows only GitHub, npm and PyPI. No district,
block or official code has been invented. Production geography stays marked
incomplete until a verified LGD export is imported. The synthetic fixture in
`tests/fixtures/locations_synthetic/` is test-only and is refused unless
`--allow-synthetic` is given, which is itself refused when `APP_ENV=prod`.

### D-03-08 — One typed settings registry; env stays env (D4)

`app/modules/reference/settings_registry.py` is the single list of business
settings. Each entry has a key, type, bounds or choices, default, unit,
description, public flag, nullable flag and owning prompt. Deployment settings and
secrets remain in env `Settings`. The registry rejects an env-only key stored in
the database, and seeding fails closed. Invalid values are rejected with no
coercion. A missing mandatory setting raises an explicit error, and nullable is
distinct from missing.

Specific rules:

- `REQUIRE_PAYOUT_BEFORE_ACCEPT` is **derived, not stored**. RECORD_ONLY does not
  require provider KYC. ESCROW requires provider payout readiness. An unknown mode
  fails closed.
- `HOLD_BUFFER_DAYS` = 5 is seeded but flagged unverified. `PROVIDER_MAX_HOLD_DAYS`
  is NULL.
- `WORKER_BROWSE_ENABLED` defaults to false.
- Honour values come from Part M, not Appendix E8. Unanswered and rejected requests
  carry no honour penalty (`HONOUR_NO_RESPONSE_DELTA` and
  `HONOUR_REJECTED_REQUEST_DELTA` are 0).
- Reminders are 18:00 and 19:30 Asia/Kolkata, and `FUND_NEXT_DAY_BY` is 20:00.
- Env-only keys: `AI_ENABLED`, `GATEWAY_FEE_PAYER`, `PAYMENT_MODE`, `FUNDING_MODE`,
  access and refresh TTLs. OTP HMAC secrets and provider credentials are env-only.
- Three Appendix A keys are superseded and are not seeded:
  `FUNDING_REMINDER_SECONDS`, `FUNDING_START_BUFFER_SECONDS` and
  `PROVIDER_MAX_HOLD_DAYS` (now NULL).

### D-03-09 — Pincodes are deferred (D3)

No pincodes table and no pincode API behaviour exist. `blocks.pincode_hint` is a
stored column only, from Part D; no endpoint reads or validates it.

### D-03-10 — Seeding preserves operator values (D4, D5, D8)

`scripts/seed_reference.py` is idempotent. A rerun reports zero inserts and zero
updates, and UUIDs do not change. Operator-changed settings and reviewed
translations are never overwritten, and are counted as `preserved`. Rows absent
from the code are counted as `absent`, never deleted. Trades and employer
categories use stable, unique slugs that are never regenerated. Appendix B
supplies 15 trades and 10 employer categories. Missing Odia names are NULL, not
invented.

### D-03-11 — Public API: six endpoints, active items only (D6)

Six endpoints under `/api/v1/ref/` (states, districts, blocks, trades,
employer-categories, config) use the existing `public_read` policy (120 requests
per 60 seconds). Items are active only, ordered `(sort_order, name_en, id)`, and
not paginated. An inactive or unknown parent returns 404. A malformed UUID returns
422 in the app's error envelope. Responses carry `display_name` and `is_fallback`,
with English as the fallback. `Vary: Accept-Language` is set, and CORS adds
`Origin` as usual. The ETag is the SHA-256 of the canonical body. `If-None-Match`
returns a bodyless 304. `Cache-Control` is `max-age=300` for lists and
`max-age=60` for config. There is no Redis response cache.

### D-03-12 — `/ref/config` is a strict allowlist (D6)

`/ref/config` returns only the 12 keys flagged public in the registry. A test
asserts that secrets, gating values and internal settings never appear.

### D-03-13 — Settings cache: one 60 s monotonic TTL, invalidated over Redis (D7)

A single named TTL of 60 seconds is measured on monotonic time. Redis pub/sub on
`mokama:settings:invalidate` drops the snapshot in every process. The publish
happens only after the commit, so a rolled-back write never publishes. The TTL
recovers any missed message. The listener reconnects with capped backoff and is
cancelled and awaited on lifespan shutdown. Concurrent refreshes are coalesced
into one query. A load that overlaps an invalidation is not stored. A Redis
outage does not affect reads. A database failure raises `ServiceUnavailable` (503)
unless a fresh snapshot is still within its TTL.

**Freshness for gating and financial keys.** Settings flagged `gating` (for
example `HOLD_BUFFER_DAYS`) always read the database and never use the snapshot.
Other keys may be up to 60 seconds stale on a process that has not yet received
the invalidation.

**Flagged against MASTER_CONTEXT Hard Rule 5.** The in-process cache is an approved
exception. The owner accepted it explicitly.

`WORKER_IMPLEMENTED` stays false. Admin mutation endpoints are out of scope.

### D-03-14 — Operator commands are explicit, atomic and reported (D8)

`scripts/seed_reference.py`, `scripts/import_locations.py`, `make seed` and
`make import-locations` run through the operator connection. Each run is one
transaction under an advisory lock. The report gives inserted, updated, unchanged,
preserved, rejected and absent counts per entity. Any rejection leaves the
database unchanged and exits 1. No destructive reset exists.

### D-03-15 — Known inconsistency: two `PaymentMode` enums (not refactored)

`app/core/config.py` and `app/db/models/enums.py` both define `PaymentMode`. The
config enum adds `MOCK`, which is refused in production. The model enum has only
`ESCROW` and `RECORD_ONLY`. Prompt 03 does not create a third enum and does not
refactor either one. A test pins both member sets so any change is deliberate.

# Prompt 04 authentication decisions (2026-12-08)

- Prompt 04 is limited to worker/employer identity authentication. Authentication
  does not activate roles, establish adult eligibility, complete profiles, verify
  identity, approve employers, or establish payout readiness. Marketplace
  authorization must re-check authoritative account/session/role state.
- The existing identity models and a minimal forward migration `0006_auth_sessions`
  hold session/recovery proof; PostgreSQL is authoritative. Access JWTs are
  signed with configured key identifiers; refresh credentials rotate and are
  protected at rest. Logout, credential changes, and replay revoke sessions.
- OTP challenge and abuse state are Redis-backed and fail closed. Codes are
  cryptographically random; stored challenge proofs use domain-separated HMAC.
  Provider acceptance is not handset delivery. Provider calls happen outside DB
  transactions; cross-system partial failures are handled without claiming
  distributed atomicity. Arena has no production SMS provider configured.
- PINs use Argon2id. Credential errors remain generic; failed-attempt accounting
  is committed even when authentication fails. OTP and PIN transitions are
  covered by integration tests using PostgreSQL and Redis.
- Normal phone change requires verification of old and new numbers in the same
  request and revokes sessions. Lost-phone recovery remains pending until
  evidence/review and notice/cooldown; elapsed time alone does not approve it.
  No administrative approval endpoint is introduced.
- Six numeric PIN digits is a conservative implementation choice because the
  prompt leaves PIN shape unspecified. Settings are registry-owned; current
  registry contains 63 definitions, 62 seeded, 12 public.

## D-05-01 — eligibility, notices, and production gate (2026-12-09)

Binding Part M and owner-approved Prompt 05 decisions apply. `self_declared`
adult eligibility processes DOB using the Asia/Kolkata local date without
retaining DOB or claiming independent verification. Pre-existing verified
adult markers preserve their provenance. Separate, role-scoped terms/privacy
notices are server-versioned; only synthetic test notices are present and they
are refused in production. Legal signoff, approved immutable notice content
and localized en/hi/or presentation are launch blockers, not assumptions.

## D-05-02 — file identity, recovery and future owners

Uploads use existing File ownership and a private local dev/test or S3-compatible
production adapter. A mutable staging object never inherits clean state:
validation and scanning refer to newly finalized content; S3 GET is version
bound and missing bucket versioning fails closed. No scanner is configured in
production. Dev/test `skipped` is never `clean`. Recovery capability proves only
new-phone possession and is scoped to a pending request; a reviewer later
must decide ownership, deliver the old-number notice and audit any mutation.
Prompt 06 owns review, Prompt 07 notifications, Prompt 23 production SMS.
Additional evidence policies, cryptographic at-rest protection for confidential
free-text explanations, production scanner/image parser, retention/reconciliation
and verified geography remain explicit dependencies. See
`docs/PROFILE_FILE_VERIFICATION.md` for detailed limitations and safety behavior.


## D-06-01 — Admin credentials and explicit review identity are separate

Part M supersedes legacy G1/G8 shorthand. User/admin audiences, signing keys,
refresh credentials and sessions are independent. An operator must attest an
actual user link or independently verified absence; no inference from email.
The review guard cannot detect otherwise undisclosed relationships.

## D-06-02 — Maker/checker is typed; notices are not delivery

Role grants and final lost-phone mutation bind a specific operation, subject
and immutable payload. Distinct current authorities and fresh proof are
required. No generic executor, emergency factor bypass or public recovery
mutation is provided. Outbox events are intent, not proof of contact. Real
completion waits for approved evidence policy and durable Prompt 07 delivery.

## D-06-03 — Keep the registry and restrict the settings writer

The only HTTP-editable key is `REQUEST_TTL_SECONDS`; changing the allowlist
requires matching typed registry and migration changes. Keep operational
settings and provider readiness outside this API. Audit and settings changes
commit together. Use versioned purpose-bound AES-GCM only for recoverable
identity secrets; hash short-lived credentials and one-time codes instead.

## D-07-01 — Durable notification materialization, no speculative producers

Prompt 07 consumes only the approved existing events and keeps each business
mutation plus its outbox intent in the same transaction. It does not add
speculative workflow producers, rewrite historical event identities, send OTP
or PIN material through notifications, or implement Prompt 08/09 behavior.
Inbox records are owner-scoped, deduplicated, immutable rendered snapshots with
versioned en/hi/or catalogues. Hindi and Odia catalogue text is unreviewed
machine translation; no production registration IDs are asserted.

## D-07-02 — Channels and production delivery remain fail-closed

In-app is required. SMS is restricted to approved critical/security notices;
WhatsApp requires explicit per-event opt-in; email is limited to verified,
permitted receipts. Missing preference never means external consent. The old-
phone security notice is mandatory and cannot be disabled. Noncritical SMS
observes the 21:00–07:00 Asia/Kolkata quiet window. Production adapters remain
unconfigured; production delivery is rejected until provider contracts,
callback authentication, verified quota/rate-card values and operating limits
are explicitly approved. No arbitrary budgets or throughput are invented.

## D-07-03 — Outbox and channel attempts are fenced, not exactly once

PostgreSQL is authoritative. Workers claim with `FOR UPDATE SKIP LOCKED`,
commit a random lease and monotonically increasing fence before doing work, and
validate both on completion. No provider call occurs inside a DB transaction.
Each notification/channel operation has a durable unique key. Defaults are five
outbox attempts and five external submissions, 30-second initial backoff, ×2
exponential growth, deterministic ±20% jitter, 15-minute cap, and 120-second
claim lease. A submission reserved before the call counts as an attempt; a crash
or timeout after that boundary is ambiguous and never automatically retried.
Provider acceptance is not delivery proof; no exactly-once guarantee is made.

## D-07-04 — Recovery cooldown requires authenticated delivered evidence

The old-phone notice event rechecks request, original verified identity, account
and approval evidence at materialization and immediately before submission.
Recipients and recovery evidence remain transient and out of event payloads
and logs. Only an authenticated, deduplicated provider receipt bound to the
operation, provider message, original identity and occurrence time can produce
trusted delivered evidence. Intent, lease, attempt, provider acceptance and
`notice_sent_at` do not qualify. Prompt 06 remains the sole finalizer and keeps
`now >= max(not_before, delivered_at + 24 hours)`; production finalization
remains blocked until the evidence and provider prerequisites are approved.

## D-07-05 — Inbox replay is session-bound and PostgreSQL ordered

Inbox cursors bind the authenticated caller. SSE uses signed caller/purpose-
bound stream positions, authenticates with the Authorization header (never a
query token), revalidates session/account on each emission/heartbeat, and uses
Redis Pub/Sub only as wake-up hints. Per-user stream positions serialize under
the user row lock so sequence order follows commit order; every wake-up is
followed by PostgreSQL catch-up. Streams are bounded and do not hold a DB
connection for their lifetime.

## D-08-01 — Durable event identity, not HTTP idempotency, is the replay key (2026-12-10)

Every Honour event carries the Part D7 durable identity
`event_type:scope_type:scope_id:user_id:role` in `honour_events.idempotency_key`
(UNIQUE). Replay of the same identity returns the original persisted outcome
even after settings change; a conflicting reason (or authorised delta) under
the same identity is rejected. Administrative adjustments add a caller-scoped
operation reference (`admin_id.operation_ref`) so their identity survives HTTP
idempotency-key expiry. Random event ids and expiring-HTTP-idempotency-only
identities are rejected by construction.

## D-08-02 — Reversal is forward compensation of the EFFECTIVE delta (2026-12-10)

Binding approval decision: one full reversal per original event, valued
−(original effective delta) and clamped; never a reversal of a reversal
(`uq_honour_events_reverses_once`, composite same-subject FKs). Historical
requested deltas remain visible: a +5 that clamped to +2 reverses as −2 and
the original row is never rewritten. Approved appeals always produce a
correction event even when its effective delta is zero (recorded and notified).

## D-08-03 — Employer `completed_work` is counter-only weight 0 — RESOLVED, APPROVED (2026-12-10)

**Resolution (approved at the Prompt 08 merge gate, 2026-12-10).** For one
eligible completed-and-paid assignment the engine records two role-scoped
durable identities on the same domain object:

* worker `completed_work` — requested delta **+5**, the worker `jobs_completed`
  counter increments once;
* employer `completed_work` — requested delta **0**, the employer
  `jobs_completed` counter increments once, the score does not change and no
  ordinary score-change notification is emitted.

The employer on-time reward remains a separate `employer_on_time` **+3** event
with its own binding eligibility; the employer is never granted +5 for
`completed_work`. Each event carries its own distinct durable identity scoped
to `(event, domain object, user, role)`, so both counters increment at most
once per role, repeated processing replays the original outcome without
duplicating counters, and a rollback preserves score, counters, events and
outbox consistency. No new score weight and no duplicate counter system is
introduced: the weight table stays as specified (worker +5) and the employer
requirement is satisfied by the zero-weight counter event.

Evidence: `test_d0803_distinct_identities_counters_and_employer_zero_weight`
and `test_d0803_outer_failure_rolls_back_score_counters_events_outbox`
(tests/integration/test_honour_merge_gate.py).

## D-08-04 — Appeal authority, independence and one lifecycle (2026-12-10)

Appeal decisions require moderator or super_admin (support denied) with the
current session and the Prompt 06 review identity attestation; the in-transaction
recheck uses the authoritative admin row, and a linked admin can never decide
their own marketplace record (blocked when independence is unestablishable).
One review lifecycle per original event; no submission deadline (72 h SLA is a
review target, no auto-approve), no withdrawal, no automatic reopen.

## D-08-05 — Admin adjustment proof, bounds and non-effects (2026-12-10)

`POST /api/v1/admin/honour/adjust` requires recent password+TOTP proof (5-minute
Prompt 06 contract), an explicit target user and role, a nonzero |Δ| ≤
min(`HONOUR_ADMIN_ADJUST_MAX`, 10), a bounded mandatory reason and a durable
caller-scoped operation id in addition to the HTTP idempotency key. There is no
set-score endpoint. Adjustments never touch counters and are conflict-of-
interest blocked and audited in-transaction.

## D-08-06 — Zero-weight fairness keys are unfailable (2026-12-10)

`no_response`, `rejected_request`, `dispute_raised` and `dispute_neutral` are
weight 0 unconditionally: registry bounds lock the four settings at 0..0 and
the service forces zero regardless of stored configuration. Historical event
weights are immutable; config never rewrites history. New HONOUR_* keys are
registry-only (no HTTP-editable settings added).

## D-09-01 — Durable all-state logical identity (2026-12-10)

`scheduled_actions.logical_key` (`{TYPE}:{entity_type}:{id}:v{gen}` /
`{TYPE}:daily:{IST date}:v{gen}`) is UNIQUE across ALL lifecycle states, not
just pending/running. Replay after done/cancelled/failed/superseded returns the
existing row untouched; a conflicting payload raises ActionConflictError;
supersession is the only way to a new generation (`generation + 1`,
`superseded_by` FK RESTRICT). The pending/running partial unique index on
`(action_type, entity_id)` remains valid and complementary: it bounds the
active set while the logical key bounds identity.

## D-09-02 — Lock order: business rows first, then the action row (2026-12-10)

Scheduled-action-first ordering is NOT automatically safe (binding correction).
Every Mode A handler locks business rows in the M8 order (job → assignment →
request → work unit → capture/tranche → operation → dispute) first, then the
`scheduled_actions` row via the mandatory fence. Lock timeouts are 5 s
(statement_timeout), and only fully rolled-back operations are retried.

## D-09-03 — Retry timing has no jitter (2026-12-10)

Backoff is exactly 30/120/600/3600/3600 seconds after failures 1–5; the 6th
durable claim is terminal (`error_class='exhausted'`) with the
`scheduler.action_failed` audit and admin alert. `run_at` moves; the original
due provenance (`original_run_at`) is never rewritten.

## D-09-04 — Outbox privileges are column-level only (2026-12-10)

The §24 permission defect was reproduced first with the real `mokama_app` role
(`UPDATE outbox_events` → InsufficientPrivilegeError on
`mokama_outbox_repro`). The fix grants UPDATE on exactly ten publisher columns;
table-level UPDATE, DELETE and TRUNCATE grants are never issued and workers
never run as the migration owner.

## D-09-05 — Admin alert delivery gap is explicit (2026-12-10)

Terminal scheduler failures and SLA alerts are recorded as mandatory audit
events with `catalogue_type` metadata plus structured logs and localized
templates (`scheduler_action_failed`, `approval_overdue`). The codebase has no
admin-recipient notification delivery channel (notifications FK to users; the
admin-only catalogue types have no producers until Prompt 13). No user-facing
delivery path was invented for admin-only alerts; this is a recorded
limitation, not silent behavior.

## D-09-06 — Manifest is a superset with §28 canonical names (2026-12-10)

The timer manifest governs every §28 canonical action type (mandatory) plus
the Part M8 narrative timer-table names. Where both names describe one timer,
§28 is canonical for future handlers; reconciliation lands with the owning
prompts (11–14). Unimplemented types cannot be scheduled and fail observably
if present; no synthetic handlers exist in the production registry.

## D-10-01 — No `job_created` outbox event in Prompt 10 (2026-12-11)

Prompt 10's brief lists "emit `job_created` outbox event" while the notification
catalogue has no such type. Emitting an unknown event type makes the outbox
publisher fail permanently, so creation emits **nothing** on the outbox and no
silent-drop route was invented. The job feed/notification that would consume
`job.created` belongs to Prompt 11, which will register the type and its
consumer together. Recorded rather than faked.

## D-10-02 — `expiry_at` is the earlier of two exact instants (2026-12-11)

`expiry_deadline = min(local midnight after start_date, (last_activity_at or
created_at) + JOB_IDLE_EXPIRY_DAYS)`. `MAX_JOB_SPAN_DAYS` bounds work duration
only and is never an expiry bound. Both bounds are exact instants (Asia/Kolkata
midnight, not "sometime that day"), the idle interval is its own registered
setting, and the action payload carries deadline provenance so a superseded
generation cannot expire a job.

## D-10-03 — Qualifying activity is creation plus substantive edits only
(2026-12-11)

Only an authorized edit that actually changes a term refreshes
`last_activity_at`. Reads, listings, scheduler ticks, retries, failed operations
and idempotent replays never do — otherwise the "30 days idle" rule would be
satisfiable by traffic the employer did not initiate. Legacy rows keep
`NULL` and fall back to `created_at`; no historical activity is fabricated.

## D-10-04 — Job codes are identifiers, not authorisation (2026-12-11)

`jobs_code_seq` is global and monotonic with no yearly reset and no truncation
(`JOB-2026-000123`; beyond six digits the full value is rendered, and
`jobs.code` is `String(32)`). Gaps from rolled-back transactions are acceptable.
The year comes from Asia/Kolkata at creation time. A code is never an
authenticator and never a primary key surrogate.

## D-10-05 — Editing never rewrites an accepted snapshot (2026-12-11)

`PATCH /jobs/{id}` requires ownership, `OPEN`, `expected_version` and the absence
of any request/assignment/reservation/tranche/work row, rechecked under the job
row lock. `job_type` is not editable at all, because switching between daily and
hourly terms would rewrite the shape of an advertisement others may already have
read. Accepted terms live in the immutable `booking_assignments.terms_snapshot`
and are never touched here.

## D-10-06 — `cancel_with_settlement` refuses until Prompt 14 (2026-12-11)

Prompt 10 has no ledger, no fee policy and no refund capability, so
`cancel_with_settlement(job, actor)` **refuses** any job that carries an escrow
tranche, recorded work, an assignment, an active reservation or a pending
request, returning a structured `409` naming the owning prompt. The settlement
deferral was not waived. Money is checked before the assignment that carries it,
so `cancellation_requires_settlement` is reachable rather than shadowed by
`job_has_assignment`.

## D-10-07 — Worker cancellation is an explicit gap, not a silent employer path
(2026-12-11)

A worker-only caller on `POST /jobs/{id}/cancel` receives
`409 worker_cancellation_not_supported` with `owner_prompt: "12"`. Worker
cancellation needs the authoritative assignment and its obligation record; until
then, pretending to succeed would create history without an obligation.

## D-10-08 — Non-owner job views never carry an address, a phone or a moderation
field (2026-12-11)

Masking projects explicit allowlists (never ORM serialization). Non-owners get
the advertised terms plus a block-level `area` (`precision: "block"`). The exact
address and pincode are owner-only in Prompt 10; post-booking disclosure requires
the authoritative assignment owned by Prompts 12/14 and is never inferred from a
status string or a client assertion. Booked-party status is derived from the
`booking_assignments` row. `is_hidden` jobs are owner-only; the admin toggle is
Prompt 18's.

## D-10-09 — A claimed expiry generation is cancelled and re-scheduled
(2026-12-11)

Only a *pending* action can be superseded, so when a substantive edit arrives
while `JOB_EXPIRE` is already claimed by a worker, the service cancels that
generation and schedules the next one in the same transaction. The stale worker's
fence then rejects it before any business write. Returning early instead (the
first implementation) left an `OPEN` job with no expiry timer at all — a real
defect the new tests caught.

## D-10-10 — Expiry is never described as employer cancellation (2026-12-11)

Automatic expiry emits `job.expired` with `origin = "expiry"`; genuine employer
cancellation emits `job.cancelled` with `origin = "employer"`. Both templates are
localized in en/hi/or and are reason-aware, so a worker or employer never reads
an automatic expiry as a choice the employer made. No Honour event and no worker
penalty is produced by either path.

## D-SEC-01 — `orjson` is removed, not upgraded (V3.1 security hotfix, 2026-12-11)

**Finding.** `pip-audit --strict` reported four advisories against the pinned
`orjson 3.13.0`, in both the runtime and the development lock:

| Advisory | Aliases | Effect |
| --- | --- | --- |
| PYSEC-2026-4403 | CVE-2026-111182, GHSA-8w9h-qcf8-jg86 | `loads()` caches object keys by 64-bit hash; a colliding key can assign a value to the wrong field in the same or a later document, hiding or overwriting an authorisation field |
| PYSEC-2026-4404 | CVE-2026-111186, GHSA-gxwc-9pfr-x84p | `dumps()` of a list/tuple in compact format can heap-overflow: a string consumes the space reserved for later numbers |
| PYSEC-2026-4405 | CVE-2026-111189, GHSA-xx49-6mph-j9xm | `loads()` of a released C-contiguous `memoryview` reads freed memory |
| PYSEC-2026-4406 | CVE-2026-120506, GHSA-x24x-6cph-g679 | `dumps()` of nested arrays in compact format can write `]` past the output buffer |

All four carry **no fix version**. `3.13.0` is the newest release on PyPI and
every 3.10.6–3.13.0 build is affected, so priority **B** (upgrade to a patched
release) is impossible.

**Origin.** `orjson` was declared directly in `pyproject.toml`
(`orjson>=3.10,<4.0`) and in `scripts/build_lock.py`'s expected-package list. It
was **not** transitive: no dependency in the tree requires it (`fastapi`,
`starlette`, `arq`, `sqlalchemy`, `boto3`, `uvicorn` and every other distribution
declare no `orjson` requirement). Only `mypy` *optionally* mentions it for
`faster-cache`, and that extra is never installed. It was **not optional** for us
either — it was a mandatory runtime pin, installed in production and development.

**Why removal is correct (priority A).** The application never used it:

- no `import orjson` / `orjson.dumps` / `orjson.loads` anywhere in `app/`,
  `tests/` or `scripts/` (verified by grep and by an import-blocker run);
- no `ORJSONResponse`, `default_response_class` override or
  `json_serializer=` on the engine; FastAPI/Starlette default to
  `starlette.responses.JSONResponse`, i.e. the standard-library `json` module;
- every canonical serializer already uses stdlib `json`:
  `app/core/idempotency.py::canonical_body`, `app/core/pagination.py` cursor
  payloads, `app/api/reference.py::canonical_json`, JWT (`pyjwt`), JSONB/Redis
  payloads and notification metadata.

`orjson` was inherited from the Prompt 00 bootstrap dependency list and never
adopted. Removing it is the smallest correction that eliminates the advisories
without changing a single line of runtime serialization.

**Serialization contracts (preserved by construction).** Because no runtime path
referenced `orjson`, removing the package cannot change an emitted byte. The
contract set was re-verified on the hotfix tree: `JSONResponse` still renders with
`ensure_ascii=False` and compact `(",", ":")` separators, so Odia/Hindi/unicode
content is emitted literally; UUIDs and datetimes keep their ISO-8601 form;
integer paise are unchanged; `canonical_body` remains key-order independent, so
existing idempotency fingerprints stay valid; JWT encoding/verification and
cursor signatures are untouched. No token, cursor or durable operation identity is
invalidated.

**Exact change.** `pyproject.toml` loses the single `"orjson>=3.10,<4.0"` line;
`scripts/build_lock.py` loses `"orjson"` from `EXPECTED["runtime"]`;
`requirements.lock` and `requirements-dev.lock` each lose exactly one line
(`orjson==3.13.0`, 51→50 and 112→111 packages). Nothing else moved. A plain
`make lock` would also have re-resolved four unrelated ranges (fastapi
0.165.2→0.167.0, boto3/botocore 1.44.20→1.44.23, idna 3.21→3.22, pyotp
2.12.4→2.12.5), which the hotfix does not authorise; `build_lock.py --constrain`
was added so the approved generator feeds the *existing* pins back as pip
constraints and only forced versions may move. The resulting diff is the single
removal above, and future security hotfixes can reuse the same switch.

**Verification.** Production and development lock audits and the installed
environment all report **no known vulnerabilities**. Strict mypy (202 files),
ruff, docs, Docker and workflow validation, the lock check, `alembic check`
(head `b4d19c73ae62`, no new migration, 66 application tables unchanged) and the
full suite (947 passed, 0 skipped, 88.08% coverage) are unchanged from the
accepted baseline.

**Residual finding (not this hotfix).** The sandbox's *interpreter-bundled*
`setuptools 66.1.1` (PYSEC-2025-49, PYSEC-2026-1918, PYSEC-2026-3447,
GHSA-xmj3-9gf7-h52w) appears only in an unfiltered `pip-audit` of a venv created
naively; it is not in either lockfile (`EXCLUDED_FROM_LOCK`), not an application
dependency, and not installed by CI (which upgrades pip and shadows it). It is
reported here rather than silently suppressed; the locked audits are clean.

## D-11-01 — E12 reliability denominator: M6 overrides the no_responses term (2026-12-11)

**Context.** E12 (`PART_E_state_machines_rules.py` @182) defines the
reliability input with `no_responses` in the denominator; Part M6 (fairness
correction) drops it. The two contracts conflict (U-1).

**Decision.** M6 wins: reliability = `(completed + 2)/(completed + no_shows +
4)` over non-reversed Honour findings inside the rolling 90-day window
(`ranking.reliability_window_start`). `no_responses` is not part of the
denominator anywhere in Prompt 11 code or tests.

## D-11-02 — Interest is not an availability mutation (2026-12-11)

**Context.** E7/§14 language suggests interest posts mark the worker
`REQUESTED`; U-9 instead treats interest as reactivatable and availability as
independent.

**Decision.** U-9 wins: a first interest inserts `JobInterest(ACTIVE)` plus a
`NULL→ACTIVE` occurrence; a withdrawn interest can reactivate with a
`WITHDRAWN→ACTIVE` occurrence while the job stays eligible. Expressing
interest never touches `is_available` and never requires it; the ack reports
`is_available` as observed (`effective_available`), not as a precondition.
Terminal-job interests are inert.

## D-11-03 — The trigger schedules, it never executes (2026-12-11)

**Context.** "Automatic match blast after job creation" could be read as
executing selection inside the creation transaction.

**Decision.** The atomic creation trigger only *schedules* the durable
`MATCH_BLAST` action (identity `MATCH_BLAST:job:{job_id}:v1`). All selection
and persistence happens in the Mode A handler under the fence. Creation
latency is unaffected by candidate-pool size; an obsolete claim (cancelled or
superseded job) is an explicit no-op.

## D-11-04 — The photo reference is a file id, never a URL (2026-12-11)

**Context.** Candidate rows carry `photo_file_id`; the mask must expose "the
approved photo representation" without inventing delivery.

**Decision.** The mask emits `photo: {"photo_file_id": str} | None` — no
storage keys, checksums, provider paths or fabricated photo URLs. No
cross-user photo delivery exists yet; that surface is a later prompt.

## D-11-05 — Job cancel cancels both timer families (2026-12-11)

**Context.** `scheduled_actions` lookups keyed on `entity_id` alone collide
because `JOB_EXPIRE` and `MATCH_BLAST` share the job id.

**Decision.** Cancellation and all claim pickers filter by `action_type`;
`JobService.cancel` cancels pending `JOB_EXPIRE` **and** `MATCH_BLAST` with
reason "job_cancelled". Blast execution revalidates E8 (including
`start_date > today IST`) after its locks, so a stale scheduled blast can
never notify for a dead job.

## D-11-06 — Quiet-hours yield to immediate delivery (2026-12-11)

**Context.** §17 contemplates quiet hours; §23 wants immediate first-three
alerts; U-10 pins plain batching windows.

**Decision.** §23 + U-10: individual `interest.received` intents publish
immediately (no quiet-hours suppression); batch summaries run at the plain
window end `[t0, t0+600s)`. Quiet hours remain out of scope for Prompt 11.

## D-11-07 — Blast geographic tiers are M6 tiers, not E12 proximity (2026-12-11)

**Context.** E12 proximity (block 1.0 / pincode 0.7 / district 0.6 / else 0.2)
scores candidates; M6 defines blast priority tiers.

**Decision.** Both exist and stay separate: proximity is a *scoring* factor
(pinned at 0.7 for pincode, U-4), while blast selection is *tier-first*
(block > district > pincode-outside-district) with score only inside a tier.
There is no nationwide blast fallback, no invented geographic adjacency, and
the 0.7 factor can never bypass same-district blast priority.

## D-11-08 — Interest batching alerts "firsts", the summary counts the rest (2026-12-11)

**Context.** U-10 requires "first three distinct firsts" to alert alone and
the fourth to trigger one batched summary.

**Decision.** "Firsts" are a worker's first activation inside the window
(same-window reactivations alert nothing and duplicate nothing). Individuals
1–3 publish `interest.received:{job}:{worker}:{epoch}`; the 4th distinct
first durably schedules `INTEREST_BATCH_SUMMARY` for the window end
(entity `interest_window`, `uuid5` window identity); later in-window firsts
add nothing. The summary notification's `count` is `distinct_firsts − 3`; a
computed `0` is an explicit no-op and a non-OPEN job never receives an
obsolete alert.

## D-11-09 — Legacy reconciliation schedules with anchors, never fabricates (2026-12-11)

**Context.** Existing OPEN jobs (job service confirms eligibility; no new
status policy) could be blasted retroactively.

**Decision.** `run_legacy_reconciliation` (explicitly authorized runs only,
max 20 per run, oldest-first) schedules `MATCH_BLAST` reusing the same
`MATCH_BLAST:job:{job_id}:v1` identity and passing `job_created_at` as the
handler's anchor. It never backfills `created_at`, never fabricates request or
notification history, never resets quotas, has no startup hook and no public
endpoint. It *schedules* — it does not execute blasts inline.

## D-11-10 — Availability expiry mutates one flag and nothing else (2026-12-11)

**Context.** Expiry could be modelled as an Honour-relevant "no-show-ish"
signal or could clear refreshed generations.

**Decision.** The `AVAILABILITY_EXPIRE` handler clears only `is_available`,
and only when `available_updated_at` still equals its anchor; a superseded or
stale generation is an anchored no-op (or fails its fence outright). No
Honour event, score change or reputation signal is ever produced. Refreshing
supersedes the pending generation (cancelled + linked, D-09-01 semantics);
disabling availability cancels it immediately.

## D-11-11 — The candidate allowlist is exact and closed (2026-12-11)

**Context.** Privacy requires a strict allowlist (U-12) with user blocks
applied bidirectionally.

**Decision.** The employer-visible candidate object has exactly nine keys:
`worker_user_id`, `display_name`, `photo`, `area`, `trades`,
`experience_years`, `honour`, `jobs_completed`, `is_available` — nothing else
may ever appear (tests assert the exact key set). User blocks exclude
blocker and blocked in every listing. Score breakdowns exist only in the admin
mirror response; ordinary user responses never contain them and support roles
cannot reach admin matching debug.

## D-11-12 — Withdrawal is never gated (2026-12-11)

**Context.** `WORKER_BROWSE_ENABLED=false` blocks new discovery; workers must
still be able to leave.

**Decision.** Only `GET /jobs/feed` and `POST /jobs/{id}/interest` consult the
gate (structured `FEATURE_DISABLED` refusal). `DELETE /jobs/{id}/interest`
always works — it is a withdrawal of consent to be considered, not a browse
action. The flag defaults to `false` and there is no HTTP settings mutation.

## D-11-13 — `latest_consent` is role-scoped (2026-12-11)

**Context.** Found by the §34 blast tests: `jobs.repository.latest_consent`
hardcoded `role == "employer"` (written for Prompt 10), so the discovery
worker-consent recheck could never pass.

**Decision.** `latest_consent` takes a `role` parameter (default
`"employer"`, preserving the Prompt 10 contract); discovery passes
`"worker"`. The SQL bulk predicates and the row-level recheck read the same
rows and the same `(version, digest)` expectations.

## D-11-14 — Empty shift sets must not construct empty disjunctions (2026-12-11)

**Context.** Found by the §34 blast tests: the booking-overlap predicate
built `or_()` with zero clauses for jobs without shift rows, which SQLAlchemy
deprecates and which broke blast execution for shift-less jobs.

**Decision.** The predicate anchors with `or_(false(), *slots)`; an empty
shift set means "no reservation can overlap", not "match nothing". Blast and
search share the one predicate.

## D-11-15 — "Not started" is the first-shift instant, not a calendar date (2026-12-11)

**Context.** Discovery's work-start gate compared `job.start_date` against
today in IST, so any job whose start date had arrived left the discovery
surface at local midnight. That invented a same-day employment restriction that
no binding source authorizes:

- **E12** (`PART_E` §E12) lists the eligibility filter as role active,
  `is_available`, trade match, no booking overlap, not previously asked, not
  suspended — there is **no** start-date clause.
- **Prompt 10 creation** (`JobService._require_not_started`) rejects a job only
  when its **first shift has already begun**, compared in `Asia/Kolkata`. A job
  created at 10:00 IST for a 14:00 IST shift today is therefore a legitimate
  `OPEN` job.
- **`JOB_EXPIRE`** (`start_date_deadline`) fires at the *following* local
  midnight, so the job is legitimately live for the whole start day.

The date-only reading made a contract-valid job undiscoverable for the rest of
its start day — a genuine defect against the Prompt 10 contract.

**Decision.** The gate is `now < start_date @ start_time (Asia/Kolkata)`,
expressed as an instant. `service.first_shift_start` / `job_not_started` are the
Python authority; `repository._feed_not_started_predicate` is the same instant
in SQL (local wall clock vs local wall clock). All four consumed surfaces use
it: blast eligibility, job-specific candidate discovery, the feed, and
interest express/reactivation. Start-date expiry stays a separate, later
boundary. A parity regression asserts SQL and Python admit exactly the same
jobs.

**Rejected.** A "future calendar date" rule. It is not in E12 and would
contradict the creation contract. There is no source that requires it.

**Same-day, boundary and negative cases now covered:** later shift today
(eligible), exact work-start instant (ineligible), already-started shift
(ineligible), future date (eligible), plus the existing visibility-window and
hidden/cancelled/expired gates.

## D-11-16 — Interest batching must not infer the current activation from row order (2026-12-11)

**Context.** Found while driving the real publisher. `_apply_interest_batching`
read the window's activation rows (`ORDER BY created_at, id`) and treated
`events[-1]` as "the activation just written". Within one transaction every row
shares the clock reading and the `id` tie-break is a random UUID, so the last
row is an arbitrary worker. Two failures followed:

1. The employer alert could name the **wrong** worker.
2. A worker could be ranked inside the individual-alert limit twice, emitting a
   fourth individual intent and never scheduling the window summary — or
   colliding with an existing `interest.received` outbox key and failing the
   user's request outright.

**Decision.** The writer passes the occurrence it created; it is never inferred
from order. The arrival rank is `distinct other workers already present + 1`,
which is entirely order-independent, and a same-window reactivation is detected
by that worker already being present. Arrivals remain serialized by the job row
lock, so the rank is stable. A same-worker reactivation consumes quota but never
alerts the employer twice in one window.

**Rejected.** Sorting by `(created_at, id)` and calling the tail "current", and
adding a sequence column purely to recover an order that the contract never
required.

## D-11-17 — `available_only` defaults to true, as the plan states (2026-12-11)

**Context.** Prompt 11 item 1 specifies `available_only (default true)`. Both
the employer route and the admin mirror shipped `default=False`, so the default
request silently promised behaviour the binding contract does not.

**Decision.** Both routes default to `true`. The flag still applies only to
*directory* search: job-scoped candidate sets always require effective
availability, because an "eligible candidates" answer must never include a
worker who is unavailable for that job. `available_only=false` therefore widens
directory search only, and never admits an unavailable worker into a blast
selection or a job-scoped eligible set.

## D-11-18 — Legacy reconciliation schedules, the scheduler executes (2026-12-11)

**Context.** The Prompt 11 report said legacy reconciliation "schedules but
never executes", which reads as an integration gap.

**Decision (clarification, no code change).** The operator entry point is
deliberately bounded to *creating* the canonical `MATCH_BLAST:job:{id}:v1`
durable action for at most 20 oldest-first eligible jobs. The resulting action
is an ordinary row in `scheduled_actions`; the normal scheduler claims it and
the registered `MATCH_BLAST` handler executes it later, exactly like a
creation-time trigger. The reconciliation run itself never performs a blast
inline — that would be a second, unbounded execution path and would fabricate
blast timestamps inside an operator call. A regression now runs a reconciled
action through claim → handler → completion to prove the full path works.

## Prompt 12 — requests and booking (2026-12-12)

Twelve binding decisions. Each one either resolves a genuine ambiguity in
`PROMPT_12.md` / Part M or records a boundary that the code enforces and that a
later prompt must not silently cross. Decisions D-12-01 to D-12-12 are binding on
Prompts 13-17 where they touch the request/booking rows.

## D-12-01 — Offered terms are captured once, never re-derived at acceptance (2026-12-12)

**Context.** `job_requests` recorded only *who* was asked and *by when*. An
acceptance would have had to read terms from the mutable `jobs` row and the
payment mode from current deployment configuration.

**Decision.** Creation writes `offer_snapshot`, `payment_mode` and
`offer_version` on the request in the same transaction that moves the job to
`REQUEST_PENDING`. Acceptance copies from that snapshot and adds only
acceptance-time provenance (`accepted_at`, `request_id`, `snapshot_version`).
The existing `trg_booking_assignment_terms_immutable` trigger then keeps the
`booking_assignments` snapshot unrewritable.

**Consequence.** A settings change, a deployment mode change or a later job
revision cannot alter what a worker accepted. A row *without* provenance (a
restored or hand-seeded database, or a pre-Prompt-12 row) is refused at
acceptance with `offer_provenance_missing` rather than accepted against invented
terms. This is deliberately a refusal, not a backfill: guessing terms would
manufacture a contract nobody offered.

**Verified by.** `test_offered_terms_are_frozen_against_later_settings_changes`,
`test_legacy_request_without_offer_provenance_cannot_be_accepted`,
`test_acceptance_snapshot_copies_terms_and_adds_only_provenance`,
`test_accepted_terms_are_immutable_in_the_database`.

## D-12-02 — One solicitation per (job, worker), forever (2026-12-12)

**Context.** The approved constraint is `UNIQUE (job_id, worker_id)`. That is a
*durable relationship*, not a per-attempt token.

**Decision.** A terminal request (rejected, withdrawn, expired) permanently ends
that pair. The listing reopens and can be offered to a different worker; it can
never be offered to the same app worker again. A genuinely new opportunity needs
a new listing.

**Consequence.** No re-solicitation loop, no second-guessing a worker's earlier
"no", and no way for repeated offers to become pressure. The service surfaces
`worker_already_requested` with the existing terminal status so an employer can
see *why* rather than guessing.

**Verified by.** `test_terminal_request_permanently_ends_the_pair_relationship`,
`test_live_offer_blocks_a_second_solicitation_of_the_same_listing`.

## D-12-03 — One global lock order, reconciled with Prompt 11's paths (2026-12-12)

**Context.** Prompt 12 introduces two authority chains (employer, worker), the
job/request rows, reservations, and the scheduler fence. Prompt 11 already took
`jobs -> worker chain -> scheduled_actions` in its job-scoped handlers and
`worker chain -> job` in its interest path.

**Decision (binding order).**

```
users -> user_roles -> worker_profiles            (actor's own worker chain, first)
users -> user_roles -> employer_profiles          (employer chain)
jobs -> job_requests -> booking_assignments -> booking_reservations
     -> job_interest -> honour rows -> scheduled_actions   (fence last, always)
```

Three rules make it hold rather than merely be documented:

1. **The actor's own chain is the first lock in every mutating transaction.**
   Acceptance re-authorizes the employer *after* locking the job and request, so
   the worker chain (occupier) strictly precedes the employer chain. Two dual-role
   users acting simultaneously therefore queue behind a single global order
   instead of crossing it.
2. **Business rows precede the scheduler fence.** `REQUEST_EXPIRE` locks
   `jobs` → `job_requests` and only then calls `ctx.fence()`; the fence is the
   *last* lock, so an expired lease cannot be discovered before the business rows
   are consistent.
3. **Prompt 11's `worker chain -> job` interest path is the known inversion, and
   it is bounded.** A worker posting interest while an employer sends that same
   worker a request for the same job can deadlock. That pair is resolved by
   PostgreSQL: the loser receives `TransactionConflict` and the whole transaction
   rolls back — no partial reservation, no stuck "sending" state. It is not
   silently retried inside a transaction that already wrote rows, because an
   in-transaction retry would re-run non-idempotent business effects.

**Not claimed.** Locking is *not* the double-booking guarantee.
`worker_active_slot_no_overlap` (GiST exclusion on `booking_reservations`) and
`uq_booking_assignments_active_job` are the guarantees; locks only make the
application-level checks cheap. No Redis lock and no read-then-write check is
load-bearing for correctness.

**Verified by.** `test_concurrent_accepts_of_one_request_have_exactly_one_winner`,
`test_accept_versus_reject_has_exactly_one_outcome`,
`test_database_rejects_overlapping_reservations`.

## D-12-04 — Availability gates new offers only, never a response (2026-12-12)

**Context.** Part M6 requires current effective availability for *new request
creation*; it does not say anything about answering an offer already received.

**Decision.** Two distinct authority levels:

* **offer gate** (`_assert_worker_can_be_offered`): account active, worker role
  active, adult eligibility, current consent, complete profile, trade match, no
  block, and **current effective availability** (24-hour freshness window);
* **response gate** (`_lock_worker_actor`): account active, role active, adult
  eligibility, profile present — **no availability requirement**.

**Consequence.** An employer can never solicit an unavailable worker. A worker
whose availability lapsed five minutes after being asked can still accept or
reject. Expiring their offer because a passive flag lapsed would trap them in a
commitment they cannot answer, which Part M6 forbids.

**Verified by.**
`test_unavailable_worker_cannot_be_offered_but_can_still_be_asked_to_respond`.

## D-12-05 — ESCROW acceptance fails closed; only RECORD_ONLY books today (2026-12-12)

**Context.** `jobs.payment_mode` must not be added (owner constraint), and the
funding lifecycle (`FUNDING_WINDOW_EXPIRE`, funding reminders, reservation
release, `ACCEPTED_AWAITING_FUNDING -> BOOKED`) belongs to Prompts 13-14.

**Decision.** The offered mode is persisted at creation. On acceptance:

* `RECORD_ONLY` → assignment `booked`, job `BOOKED`, reservations active. The
  commitment is confirmed by agreement alone; there is no funding step to wait
  for, so `provider IS NULL` and the DB check
  `payment_mode_provider_consistent` is satisfied honestly.
* `ESCROW` → `EscrowUnavailableError` with `owner_prompt: "14"`,
  `offered_payment_mode`, `boundary: future_prompt_owned`. The transaction rolls
  back entirely: no assignment row, no reservation, no job transition, no
  Honour event, no outbox intent, request still `PENDING`.

**Consequence.** There is no stranded active reservation, no unfunded "confirmed"
booking, no fake provider reference, and no placeholder handler pretending to
confirm a payment. An ESCROW offer is still *offered honestly* — the worker is
told the arrangement up front — but cannot be accepted until funding exists.

**Prompt 14 activation checklist** (what must exist before this refusal is
lifted): the `ACCEPTED_AWAITING_FUNDING` job edge, a funded-obligation row with a
real deadline, `FUNDING_WINDOW_EXPIRE`/`FUNDING_REMINDER` registered handlers, a
release path that expires the reservation and returns the job to a valid state,
`BOOKING_EXPIRE` vs `FUNDING_WINDOW_EXPIRE` resolved (see D-12-10), and the
`payment_mode_provider_consistent` check satisfied by a real provider reference.

**Verified by.**
`test_escrow_acceptance_fails_closed_without_stranding_a_reservation`,
`test_mock_payment_mode_is_never_offered`.

## D-12-06 — Rejection is measured once and never penalised (2026-12-12)

**Decision.** Accept and reject both set `responded_at` and
`response_seconds`, both count as *answered*, and both are neutral for Honour.
Withdrawal and expiry set neither. Statistics are recomputed from the rows
(`answered_response_average`) after every answering transition, so they are
idempotent under replay: two responses on two different requests average
correctly, and a replayed response cannot double-count.

`no_responses` is **not** incremented by this prompt. A worker who is silent is
not punished by Prompt 12, because Prompt 12 has no authority to define adverse
Honour events (owner constraint).

**Verified by.** `test_rejection_is_measured_but_never_penalised`,
`test_withdrawal_is_not_a_worker_response`,
`test_response_statistics_are_answered_only_and_duplicate_safe`.

## D-12-07 — Withdrawal is employer-only, atomic with cancellation (2026-12-12)

**Decision.** Only the owning employer may withdraw, only while `PENDING`
(`POST /jobs/{id}/requests/{rid}/withdraw`, which also verifies the request
belongs to that job — a mismatched pair is `404`, never a cross-job write).
Withdrawing reopens the listing through the same `_close_job_after_request` path
used by rejection and expiry (reopen while the listing is still valid, otherwise
`EXPIRED`). Cancelling a job in `REQUEST_PENDING` withdraws the pending request
in the *same* transaction and cancels its expiry, so a worker is never left
holding an offer to a cancelled listing.

**Verified by.** `test_withdraw_reopens_the_listing`,
`test_job_cancellation_atomically_withdraws_the_pending_offer`,
`test_accepting_a_cancelled_listing_fails_cleanly`,
`test_employer_cannot_withdraw_another_employers_intent`.

## D-12-08 — `REQUEST_EXPIRE` is real, and due does not mean authorized (2026-12-12)

**Decision.** `REQUEST_EXPIRE` is registered as a TRANSACTIONAL handler and the
manifest marks it `readiness="implemented"`, owner `12`. The action's deadline is
the request's own `expires_at` (generation 1, logical key
`REQUEST_EXPIRE:job_request:{id}:v1`). The handler:

1. locks `jobs` then `job_requests`;
2. `ctx.fence()` — claim currency, lease and fencing token;
3. revalidates live: row exists, still `PENDING`, `sent_at`/`expires_at` equal the
   payload's, `now >= expires_at`, job matches;
4. writes **only** `status = EXPIRED` (no `responded_at`, no
   `response_seconds`, no Honour), closes the listing via
   `_close_job_after_request`, and enqueues `request.expired` (+ `job.reopened`
   or `job.expired`).

A scheduler running early returns a `noop` with `deadline_not_reached` and
leaves the row `PENDING`; a scheduler running late still expires (it never
extends validity); a superseded/terminal request is a `noop` because the
business transition already cancelled the action. Authenticated acceptance is
also gated at read time (`now >= expires_at` → `request_expired`), so a late
scheduler can never widen the window.

**Verified by.** `tests/integration/test_requests_scheduler.py` (7 tests) and
`test_acceptance_after_the_deadline_is_refused_even_unswept`.

## D-12-09 — Answered-response statistics are lifetime and row-derived (2026-12-12)

**Decision.** `worker_profiles.avg_response_seconds` is recomputed as the mean
`response_seconds` over rows with `responded_at IS NOT NULL` (accepts and
rejects), via the partial index `ix_job_requests_worker_responded_at`. It is
lifetime, not windowed; no decay, no cap, no adverse event. `no_responses` is
left untouched (see D-12-06).

**Consequence.** Statistics are a projection of history, so they cannot drift
from the rows that justify them, and a retried transition is harmless.

## D-12-10 — `BOOKING_EXPIRE` ownership is unresolved; it is not an alias (2026-12-12)

**Context.** The V3 contracts describe a booking-level expiry distinct from the
funding window. The prompt table assigns the funding family to Prompt 14.

**Decision.** `BOOKING_EXPIRE` stays `readiness="future"`, owner `14`, and is
**not registered**, not scheduled, and not referenced by any code path. It is
**not** claimed to be an alias of `FUNDING_WINDOW_EXPIRE`: an alias would collapse
two different subjects (an unfunded *booking* vs a funding *obligation*) into one
identity and make the eventual semantics unrecoverable. `ALIAS_TO_CANONICAL`
therefore does not contain it; only the one genuinely established equivalence
(`HOURLY_CLOCK_OUT_REMINDER` → `SESSION_REMINDER`) is listed.

**What Prompt 14 must decide.** Whether booking expiry is a state of the
assignment (`accepted_awaiting_funding -> expired`) driven by
`FUNDING_WINDOW_EXPIRE`, or a separate subject with its own deadline. Prompt 12
declares the assignment edge
`(accepted_awaiting_funding, expired, owner 14)` in
`FUTURE_ASSIGNMENT_EDGES` so whichever decision is taken has a named home.

## D-12-11 — Fast-accept Honour fires only for RECORD_ONLY (2026-12-12)

**Context.** Part M allows a RECORD_ONLY fast-accept Honour event now; the ESCROW
equivalent depends on confirmed funding (Prompt 14).

**Decision.** On a RECORD_ONLY acceptance inside the configured response window,
`apply_event(FAST_ACCEPT, assignment_id=..., role="worker")` is called through the
existing Honour authority — no new score, no new table, no direct
`honour_score` write. ESCROW never reaches this code (acceptance fails closed
first), so no Honour event can exist for an unconfirmed arrangement.

**Verified by.** `test_record_only_acceptance_creates_commitment_immutably`
(asserts exactly one `fast_accept` event with `effective_delta == 2`).

## D-12-12 — Two new notification types, and `booking_funded` is never reused (2026-12-12)

**Decision.** Prompt 12 adds six notification types end to end (catalogue
`REQUIRED_TYPES`, `EVENT_NOTIFICATION_TYPES`, `EVENT_FIELDS`, en/hi/or
templates): `request_received`, `request_accepted`, `request_rejected`,
`request_expired`, `request_withdrawn`, `job_reopened`. Every intent is written to
`outbox_events` in the same transaction as the business effect, keyed by a
durable identity (`request.accepted:{id}` etc.).

`booking_funded` is **never** emitted for a RECORD_ONLY booking: no funding
happened, and claiming one would fabricate a financial event. `job_reopened`
carries the "your listing is live again" message instead.

**Consequence.** Owners/recipients are explicit in each payload (`user_id`,
`role`), and a missing template fails `validate_catalogue_completeness()` in CI
rather than silently dropping a notification at runtime.

## Prompt 12 — final merge gate (2026-12-12)

Owner acceptance review of PR #16 asked for 19 evidence areas, reusing the
delivered evidence and adding targeted regressions only where critical evidence
was missing. Three genuine defects were found and corrected inside the approved
scope. They are recorded here because each one changes a guarantee a later prompt
must not quietly undo.

## D-12-13 — The offer guard is a row guard, because the grants cannot be one (2026-12-12)

**Context.** `offer_provenance_complete` proves the three provenance columns move
*together*; it says nothing about whether they may move at all. Prompt 02 grants
`mokama_app` table-level `INSERT`/`SELECT`/`UPDATE`/`DELETE` on every non-append
table, and `information_schema.column_privileges` confirms column-level `UPDATE`
on all fifteen `job_requests` columns — including `offer_snapshot`,
`payment_mode` and `offer_version`. An offered wage, date, shift set, maximum
payable hours or payment mode could therefore have been rewritten after the
worker saw the offer: exactly the defect the snapshot exists to prevent.

**Decision.** A `BEFORE UPDATE OR DELETE` row trigger,
`trg_job_request_offer_immutable` → `guard_job_request_offer()`, mirroring the
established `guard_booking_assignment_terms()` pattern:

* any `DELETE` of a request row is refused (`job requests are permanent
  solicitation history`, SQLSTATE `55000`) — a solicitation is durable history,
  not scratch data;
* a no-op is allowed when `ROW(offer_snapshot, payment_mode, offer_version)` is
  not distinct;
* a row that carries **no** offer can **never** acquire one: an `UPDATE` may not
  populate provenance from all-`NULL`, partially, or at all. Provenance is
  created only by the `INSERT` that solicits the worker (see D-12-16);
* every other change to the three columns is refused, including clearing them to
  re-write them, and including changing all three together.

Lifecycle columns (`status`, `responded_at`, `response_seconds`, `updated_at`,
`expires_at`, `source`) stay writable.

**Consequence — the runtime role's behaviour really did change.** `mokama_app`
retains `DELETE` on `job_requests` (Prompt 02's grant set is untouched) but every
delete is now refused by the trigger. That is intentional and is the one place
where Prompt 12 tightened an existing grant in effect rather than in form: no
application code deletes request rows (verified by inspection of the whole
`app/` tree during the gate), so only an out-of-band writer is refused.

**Verified by.** `tests/integration/test_requests_grants.py` — nine prohibited
offer mutations parametrised, each over an authenticated `mokama_app`
connection, each asserting the failure is *not* `permission denied` (proving the
guard, not the grants, is the protection); the NULL-clear refusal; the
legacy-row attach-once path on its own listing; the DELETE refusal; the trigger's
existence alongside the retained `UPDATE`/`DELETE` privileges; and the single
offer home (67 tables, `job_requests` the only request-shaped table).

## D-12-14 — A reopen supersedes; the generation is never hard-coded (2026-12-12)

**Context.** Rejection, withdrawal and request expiry all return the listing to
`OPEN`, which must own a live `JOB_EXPIRE` obligation again. The delivered
`_rearm_job_expiry` scheduled generation **2**. On the second reopen that
generation already existed: `scheduler.supersede` cancelled the live timer and
the insert could not recreate it, so the listing stayed `OPEN` with **no timer at
all** and could solicit workers indefinitely. A probe reproduced it exactly:
`[(cancelled, 1), (cancelled, 2)]` with `live_job_expiry = []` from cycle 2.

**Decision.** `_rearm_job_expiry` now:

1. recomputes the deadline from the *live* facts
   (`expiry_deadline(start_date, created_at, last_activity_at, JOB_IDLE_EXPIRY_DAYS)`);
2. if that deadline is already past, cancels the timer and reports "overdue" so the
   caller closes the listing instead of re-arming a deadline that can never fire;
3. otherwise calls `scheduler.supersede(..., reason="job_reopened")`, which links
   the replaced generation through `superseded_by` and writes `cancel_reason`
   starting `superseded:job_reopened`;
4. on `InvalidActionStateError` (a completed or cancelled row already owns that
   generation) schedules `latest_generation() + 1` after a `session.flush()`.

**Consequence.** Every reopen yields a strictly newer pending generation whose
row is claimable by the real handler, no matter how many cycles occur, and no
completed generation's identity or result is ever rewritten.

**Verified by.** `tests/integration/test_requests_reopen.py` — a live timer after
every one of four reject cycles; supersession with the successor link; a completed
no-op left byte-identical while the next generation is scheduled; and the recreated
generation actually executing `OPEN → EXPIRED` through the production handler.

## D-12-15 — A terminal request is history, not a commitment (2026-12-12)

**Context.** `JOB_EXPIRE`'s commitment probe counted **any** request row. Once a
request reached `REJECTED`/`WITHDRAWN`/`EXPIRED`, that row still answered "there
is a commitment", so the handler no-opped forever. Combined with the reopen path
re-arming the deadline, a listing whose new deadline had already passed (or whose
offers had all ended) could never expire: it was permanently `OPEN`.

**Decision.** The probe is `pending_request_exists` — an outstanding `PENDING`
offer — OR'd with the live assignment, active reservation, escrow tranche and work
record checks. `any_request_exists` is retained and documented as *history*
(a terminal answer blocks a new solicitation of the same pair forever, D-12-02);
it is no longer a commitment test. The handler additionally calls
`_keep_reopened_listing_armed(ctx)`: when its re-read finds no pending generation
and the payload deadline is still in the future, it schedules the next generation
with the same payload so the engine re-evaluates later instead of silently
dropping the obligation.

**Consequence.** A terminal answer no longer makes its listing immortal, and the
no-op cases stay honest: `state_moved_on` when the listing is no longer `OPEN`,
`deadline_superseded` when the payload no longer matches the live anchor,
`deadline_not_reached` when the timer fired early.

**Verified by.** `test_pending_request_outliving_the_job_deadline_is_never_stranded`,
`test_completed_expiry_noop_is_never_rewritten_by_a_reopen`, and the probe that
reproduced the original state (`/tmp/dbg.py` → `{'expired_at': …}`, job `EXPIRED`).

## D-12-16 — A legacy request can never acquire offered terms (2026-12-12)

**Context.** D-12-13's guard originally allowed one transition from all-`NULL`
provenance to all-populated provenance, described as an "operator repair of a
pre-Prompt-12 row". The final narrow integrity review asked whether that path
lets ordinary runtime access *reconstruct* an employment agreement the worker was
never offered. It does.

**Probe result (before the correction), all over an authenticated `mokama_app`
connection.** A genuine legacy `PENDING` request (all three provenance columns
`NULL`) was updated with an arbitrary `offer_snapshot`, `payment_mode` and
`offer_version`. That `UPDATE` succeeded, and the row was then **accepted** into
`booking_assignments.status = 'booked'` with a `terms_snapshot` derived from the
forged offer. `verify_offer_matches_job` did not help: it compares the offer with
the *live job*, so a forger who copies the job's own terms passes it. The
`NOT NULL` columns (`sent_at`, `expires_at`) are already on the legacy row, so
nothing else refuses either. Only a deliberate mismatch (a different wage, or a
funding plan that does not match) blocked the probe — that is not a guarantee, it
is an obstacle.

**Decision.** Remove the NULL → populated runtime path entirely. The guard now
raises `a request without offered terms can never acquire them; its provenance is
permanently incomplete` (SQLSTATE `55000`) on any attempt to change provenance on
a row that carries none. Nothing else changes:

* `INSERT` is untouched — the guard is `BEFORE UPDATE OR DELETE`, so a legitimate
  new offer is created exactly as before;
* lifecycle writes (`status`, `responded_at`, `response_seconds`, `updated_at`,
  `expires_at`) are untouched;
* existing legacy rows are preserved as they are, and stay **unacceptably
  incomplete** rather than being supplied with invented terms;
* no backfill or recovery workflow, no new table, no new dependency.

**Consequence.** A legacy request without authoritative provenance is now
permanently unusable for acceptance (`offer_provenance_missing`) — the honest
outcome, and the one D-12-01 already promised. An operator who genuinely needs to
solicit a worker re-issues the offer through the service, which captures real
terms at `INSERT` time; history is never rewritten to fake one.

**Verified by.** `test_a_legacy_request_can_never_acquire_offered_terms` in
`tests/integration/test_requests_grants.py`: as `mokama_app`, a full forgery (a
snapshot matching the live job), a payment-mode-only write and a
version-only write are each refused with `permanently incomplete` and no
`permission denied`; the row keeps all three columns `NULL` and stays `PENDING`;
acceptance by a fully eligible worker is refused `offer_provenance_missing` with
zero assignments; and the runtime-created offer on the same fixture is still
intact, proving `INSERT` is unaffected.

## D-14-01 — E9 compensation includes exactly 12 hours; Honour does not (2026-12-24)

**Owner decision (PR #18 boundary review).** Employer cancellation at or within
12 hours before scheduled start attracts `CANCEL_LATE_COMP_PCT` (default 25%) of
the first day's wage, from funded unearned principal; the remainder is refunded.
The employer Honour penalty remains strictly less than 12 hours (default −3):
at exactly 12 hours there is no Honour event. More than 12 hours before start
remains a full refund without Honour. For a 1,000-paise funded first day:
12h+1s = 0 compensation / 1,000 refund / no Honour; exactly 12h = 250 / 750 /
no Honour; 12h−1s = 250 / 750 / −3 Honour. The 50% trusted-arrival rule and
worker-cancellation rules are unchanged. Completed past days remain earned and
cannot be refunded by later cancellation; compensation never replaces earned wage
(Part M M3).

The prior E9 equality test expected full refund and the standalone Honour test
used a mismatched scope at equality; neither overrides the owner-approved plan.
The producer and Honour authority retain separate comparisons: compensation is
inclusive, Honour remains strict. The canonical E8/E9 and settings descriptions
now state the boundary explicitly; tests verify both sides, equality, confirmed
principal conservation and prior earned wage.

## D-15-01 — The no-show cutoff is shared, and an unresolved NO_SHOW blocks job completion (2026-12-27)

**Context.** Part E4 derives a job outcome when every day is PAID, ABSENT,
NO_SHOW *(resolved)* or CANCELLED. The parenthetical is load-bearing: after
a verified no-show the employer still has 24 hours to choose reopen or
cancel, and the expiry timer auto-reopens. An early implementation treated
NO_SHOW as unconditionally terminal, so on a single-day job the declaration
itself completed the job and assignment — leaving the decision endpoint and
the decision-expiry handler with no live assignment to act on.

**Decision.** (1) The cutoff `min(start + 4h, shift end)` is calculated once
(`app.modules.honour.events.no_show_cutoff`, re-exported by work state) and
shared by the declaration timer and the Honour evidence, so they can never
disagree. (2) `maybe_complete_job` refuses to complete while any NO_SHOW day
has no recorded decision event (`noshow-decision:{day_id}:…`), exactly like
a DISPUTED day blocks completion for Prompt 17. The decision writes its
event before the reopen/cancel/completion branches run, so the cascade
after a decision is unaffected.

**Consequence.** Single-day and last-day no-shows keep the job `BOOKED` and
the assignment live until the employer (or the expiry) decides; only then
does the job reopen, cancel, or complete. Refunds in flight for the
no-show day do not block because they are employer money returning, not an
unresolved obligation.

**Verified by.** `test_single_day_no_show_waits_for_employer_decision`
(service), `test_work_endpoint_no_show_decision_cancel` (HTTP), and the
multi-day decision/expiry cases in `tests/integration/test_work_daily.py`.

## D-15-02 — A funded bonus top-up may capture after assignment completion, for approved days only (2026-12-27)

**Context.** An approval-time bonus is a distinct top-up tranche and never
blocks the base wage: the base release settles first, which flips the day
to PAID and completes a single-day assignment. Prompt 14's capture gate
then classified the employer's subsequent bonus capture as
`LATE_REFUND_REQUIRED` solely because `assignment.status == "completed"`,
even though the top-up carried its own live funding deadline
(`funding_window_seconds` from the immutable snapshot) and live order.

**Decision.** The capture disposition keeps every existing check (order
status/expiry, tranche deadline, account validity, amount identity) and
adds one narrow exception: a `topup` tranche for a work day in
APPROVED/AUTO_APPROVED/PAID may capture when the assignment is completed.
Base tranches, hourly top-ups, and top-ups for unapproved/cancelled days
are unchanged. `on_topup_funded` then releases the bonus against the
already-paid day through the ordinary reserve path.

**Consequence.** The base wage settles at provider speed regardless of the
optional bonus, and the bonus is never lost merely because it was funded
second. Nothing about expiry is relaxed: an expired order or deadline
still makes the capture late and refundable.

**Verified by.** `test_bonus_cap_and_topup_funded_after_approval_releases`
in `tests/integration/test_work_daily.py` (base PAID first, then capture →
release 10000, tranche RELEASED).

## D-15-03 — Webhook-driven settlement threads the settings service (2026-12-27)

**Context.** Prompt 15 made provider confirmation the trigger for
work-day PAID, job completion and the completed-work/on-time Honour
events. The HTTP and scheduler paths passed the registry settings service,
but the webhook/inbox path (`OutboxPublisher → dispatcher.inbox →
confirm_operation`) carried no settings reader, so lifecycle code fell back
to typed registry defaults there — configured Honour deltas and policy
values silently did not apply to the path that actually completes jobs.

**Decision.** `OutboxPublisher` accepts an optional `settings_service`;
the production ARQ worker passes its shared `SettingsService`, and
`dispatcher.inbox` threads it into `confirm_operation`. Publishers built
without one (existing tests/stubs) keep the previous registry-default
fallback in the lifecycle reader, so no caller changes are forced.

**Consequence.** One settings authority governs completion Honour and
policy on every path that can settle money. The fallback remains only as a
defensive default for unconfigured callers, matching the Prompt 14
precedent in `funding.py`.

**Verified by.** `mypy` strict on the touched files and the full
Prompt 14/15 PostgreSQL suites settling through the publisher path
(`test_escrow_lifecycle`, `test_work_daily`, `test_payments_*`).

## D-15-04 — A no-show reopen relists only the remaining dates (2026-12-27)

**Context.** Final-acceptance review proved a reopened listing could not
actually be rebooked through the supported services: past shifts are never
reopened (Part M1), so the historical `start_date` made every request-path
gate fail (`job_already_started`, expired listing, infeasible response
window), the any-assignment-ever probe refused a second solicitation, and
the bootstrap would have derived all five original dates for a replacement.
Rolling funding had a parallel seam defect: `create_orders` accepted only
`accepted_awaiting_funding`/`booked`, so once the first arrival moved an
assignment to `in_progress` no later day tranche could ever be funded —
while the capture path already accepted `in_progress`.

**Decision.** The reopen branch relists the job for its remaining dates:
`start_date` moves to the first still-future cancelled day, `days_count`
shrinks to the remaining span, the reopen refreshes `last_activity_at`
(it is the employer's relisting act), and the Prompt 10 `JOB_EXPIRE`
obligation is re-armed with the new provenance (supersede, else next
generation). The original assignment's snapshots, work days, tranches and
Honour history are untouched. `create_request` now refuses only on a
*live* assignment (`accepted_awaiting_funding`/`booked`/`in_progress`,
mirroring the partial unique index); the one-solicitation-per-worker-per-
listing identity still bars re-offering the no-show worker. Separately,
`create_orders` accepts `in_progress` assignments so rolling tranches stay
fundable during execution, exactly like the capture gate.

**Consequence.** A replacement booked through the real request/booking
services receives fresh identities for the remaining dates only; prior
settled/outstanding wages are preserved, a late confirmation on the
cancelled original assignment remains valid and cannot complete the
relisted job (its status is terminal), and expiry provenance stays honest
for the new span.

**Verified by.** `test_five_day_no_show_replacement_escrow_end_to_end` and
`test_five_day_no_show_replacement_record_only_end_to_end` (D1 settled, D2
completed-outstanding, D3 verified NO_SHOW, D4/D5 replacement-only, late
old-assignment confirmation, money conservation, single derivations), plus
the rolling/`in_progress` funding path exercised inside the ESCROW case.

## D-15-05 — Worker-reported receipts and capture-path settings (2026-12-27)

**Context.** Two settlement seams still diverged from their contracts.
Part M M4 lets the worker report receipt independently, but
`declare_external_payment` was employer-only, so a worker who was actually
paid without an employer declaration had no supported path. And while
D-15-03 threaded settings into settlement confirmation, the capture path
(`dispatcher.inbox → funding.capture`) still activated work timers and the
fast-accept Honour event with registry defaults.

**Decision.** Either party may declare an external payment (employer:
payment made; worker: receipt reported); only the declarer's counterparty
may confirm or contest that exact declaration, self-response stays
forbidden, and notifications route to the party who must act/respond.
`funding.capture` accepts the settings reader and threads it into
`schedule_activation` and the fast-accept derivation, with the previous
registry-default reader retained for callers that pass none.

**Consequence.** Worker-reported receipts settle only on employer
acknowledgment (silence still confirms nothing), contested reports mirror
`CONTESTED` without fabricating payment, and configured settings govern
activation timers on the webhook path as they already did on HTTP and
scheduler paths.

**Verified by.** `test_record_only_worker_reported_receipt_settles_on_employer_ack`
and `test_record_only_worker_receipt_contested_by_employer`; capture-path
threading exercised by the full escrow/work suites through the publisher.

## D-15-06 — Mutual early finish belongs to Prompt 15 (2026-12-27)

**Context.** Part M M5 allows early finish only by mutual agreement or
support review, and the finish window opens at `end − 60m`. The initial
Prompt 15 build let the worker finish unilaterally anywhere in that window,
starting the 24h approval clock before the scheduled end without the
employer — the acceptance review flagged this as a completeness gap, not a
deferral: mutual worker–employer early completion is Prompt 15 scope, while
human support adjudication stays Prompt 17.

**Decision.** Inside `[end − 60m, end)` the worker requests
(`work_finish_requests`, one pending per day) and the employer explicitly
accepts or rejects. A request alone never finishes the day and schedules no
timer; silence never completes it. Only acceptance runs the shared finish
transition (single `work.finished` event, approval timers from the
acceptance instant). The ordinary unilateral tap is available at/after the
scheduled end regardless of any pending request, which is superseded in the
same transition; acceptance after the scheduled end lapses
(`early_finish_request_lapsed`). No wage reduction, unused-time refund,
invented presence evidence, or duplicate timers/Honour/financial operations
are introduced. Support-review early finish (employer unreachable, contested
finish) remains Prompt 17.

**Consequence.** `record_finish` refuses before the scheduled end with
`finish_window_not_open` (before the window) or
`early_finish_requires_mutual_agreement` (inside it); tests that finished
unilaterally in the last hour now finish at the scheduled end or through the
mutual path. The day GET exposes the latest `early_finish_request`.

**Verified by.** `test_early_finish_request_window_and_single_pending`,
`test_early_finish_reject_keeps_day_and_allows_new_request`,
`test_early_finish_accept_starts_approval_clock`,
`test_early_finish_silence_never_completes_and_normal_finish_supersedes`,
`test_early_finish_accept_after_scheduled_end_is_refused`,
`test_early_finish_party_authorization`, and
`test_work_endpoint_mutual_early_finish` over HTTP.

## D-15-07 — No-show timing uses one shared immutable booking policy (2026-12-27)

**Context.** The cutoff was a frozen constant in `honour/events.py` while
`NO_SHOW_DECLARE_SECONDS`/`NO_SHOW_REMINDER_SECONDS` existed as registered
settings that the reminder/materialization paths read live. Changing a live
setting would have moved deadlines for already-accepted bookings on some
paths and not others — HTTP, scheduler and Honour could disagree.

**Decision.** One authoritative calculation, fed by the immutable
booking-policy snapshot: cutoff `min(scheduled_start + declare_after,
scheduled_end)`, reminder `min(scheduled_start + reminder_after,
cutoff − 15m)`, scheduled only if in the future. The offsets are captured at
offer time into the financial-terms snapshot
(`no_show_declare_seconds`/`no_show_reminder_seconds`, defaults 14400/7200,
registry bounds 60..86400) via `payments.policy.financial_terms`; snapshot
validation tolerates their absence in historical snapshots and refuses
corrupt present values. Resolution (`honour.events.no_show_policy_seconds`)
falls back per-field to the previously binding 4h/2h defaults for historical
snapshots — deterministic compatibility with no fabricated provenance. No
new public or admin setting-mutation endpoints are exposed.

**Consequence.** Later live-setting changes never reinterpret accepted
bookings; the reminder handler, activation materialization, manual declare
eligibility and Honour validation all resolve the same snapshot policy. The
exact cutoff still applies when the scheduler runs late, `UNFUNDED`
ESCROW shifts keep the no-penalty path, and no penalty can fire after a
recorded arrival.

**Verified by.** `test_no_show_timing_uses_immutable_snapshot_policy`
(offer-time settings → snapshot → timer instants → manual eligibility under
a conflicting live setting); unit coverage in `test_work_state.py`
(snapshot resolution, historical defaults, corrupt fallback, reminder cap)
and `test_payments_policy.py` (historical snapshot acceptance, corrupt
refusal).

## D-15-08 — Historical timer reconciliation never fabricates facts (2026-12-27)

**Context.** Bookings accepted before an incident (or under pre-correction
materialization) may be missing activation timers or carry deadlines computed
from then-live settings. Operators need a safe sweep that restores missing
timers without rewriting history or inventing outcomes.

**Decision.** `work/reconcile.reconcile_work_timers` is a small internal,
batched (keyset-cursor, restart-safe), idempotent operator command. Under
the canonical chain lock it revalidates each pre-finish daily unit on a live
booking and schedules only missing applicable timers at their original
snapshot-derived deadlines; correct timers are untouched. `UNFUNDED` and
waiting-funding ESCROW days are skipped, terminal scheduler history is
preserved, and wrong-deadline/terminal/past-due cases become review-required
with day ids — never silently moved, resurrected, or auto-executed. Dry-run
reports the plan and writes nothing. Reconciliation never invents
attendance, declares fault, penalizes retroactively, manufactures
confirmation, alters wages, reopens assignments, or initiates
approval/release/refund. Support adjudication of review-required days
remains Prompt 17 work.

**Verified by.** `test_timer_reconciliation_schedules_missing_and_is_idempotent`
(including dry-run), `test_timer_reconciliation_past_deadline_is_review_required`,
`test_timer_reconciliation_skips_unfunded_escrow_days`,
`test_timer_reconciliation_wrong_run_at_is_review_required`, and
`test_timer_reconciliation_batches_with_cursor`.

## D-16-A — Hourly seconds-to-minutes rounding (2026-12-27)

**Context.** Prompt 16 computes `worked_minutes` from authoritative server
`clock_in_at` and `clock_out_at` timestamps. A deterministic rounding rule is
needed for second boundaries without truncating individual timestamps or using
floating-point arithmetic.

**Decision.** Use `ROUND_HALF_UP` to the nearest whole minute for the complete
recorded session elapsed duration (`Decimal` / integer arithmetic only). Preserve
original `clock_in_at` and `clock_out_at` timestamps at full precision; apply
minute rounding once to total elapsed duration (`0m00s→0`, `0m29s→0`, `0m30s→1`,
`0m59s→1`, `1m00s→1`, `1m29s→1`, `1m30s→2`, `59m30s→60`, `60m30s→61`).
Zero or negative elapsed durations are rejected as ordinary completion. Positive
sessions that round to zero retain recorded evidence for correction/review and
are never silently marked paid, forfeited, or awarded completion Honour. This
rounding policy remains subject to applicable wage-policy validation before
production activation.

## D-16-B — Wage proposal representation for hourly reductions (2026-12-27)

**Context.** `WageProposal` stores monetary `amount_paise` for daily work.
Hourly reduction proposals also need explicit minute-level provenance so the
worker sees both time and monetary consequences before accepting.

**Decision.** Reuse `WageProposal.amount_paise` without changing its monetary
meaning. Preserve explicit minute-level provenance (original recorded minutes,
original calculated wage, proposed approved minutes, proposed wage, monetary
adjustment, accepted rate/policy, session/assignment/proposal identity, worker
acceptance evidence, and server timestamps) in immutable `HourlySessionEvent`
and audit metadata. Never infer `approved_minutes` solely by dividing a rounded
monetary amount by the hourly rate. No unilateral reduction is permitted.

## D-16-C — Minimal forward schema for hourly execution (2026-12-27)

**Context.** Prompt 15's `0007_work_execution` already created
`hourly_sessions`, `hourly_session_events`, and `session_id` support on
`wage_proposals` and `arrival_checks`.

**Decision.** Add a single minimal forward migration
`0008_hourly_work_execution` adding two nullable provenance columns to
`hourly_sessions`: `clock_in_confirmed_by VARCHAR(16)` (CHECK against
`WorkActor`) and `no_show_declared_at TIMESTAMPTZ` (CHECK coherent with
`status = 'NO_SHOW'`). Historical rows and previous migrations are untouched;
no duplicate employment, attendance, or payment tables are introduced.

## D-16-D — Hourly payable minutes, approval bounds and additional hours (2026-12-27)

**Context.** The PR #20 audit found the clock-out writing `computed_amount_paise`
(the funding anchor used by `base_tranches`), approval paying more than the
recorded work, reductions deducted twice, and worked time truncated to funded
capacity. Owner decisions O3A/O7A bind the shape of the fix.

**Decision.**

1. `computed_amount_paise` is the **immutable funding anchor**, written once by
   the bootstrap from `max_minutes × rate`. Clock-out writes `clock_out_at`,
   `worked_minutes` (ROUND_HALF_UP on the exact recorded duration) and the new
   `payable_minutes` only.
2. O3A: ordinary payable minutes start at `max(scheduled_start_at, clock_in_at)`.
   Earlier presence is preserved as `early_arrival_seconds` evidence but is not
   automatically paid work.
3. O7A: approval enforces `0 ≤ approved_base_minutes ≤ min(worked_minutes,
   contracted_max)` against the persisted record; over-approval is refused
   (`approved_minutes_exceed_work`), never clamped silently.
4. O7A/O6: additional legitimate minutes live in
   `approved_additional_minutes`, are payable only when a durable funded
   occurrence-specific authorization covers them, and are never capped by the
   contracted maximum. Minutes beyond funding stay visible as
   `outstanding_overage_minutes` — an identified obligation for Prompt 17, not a
   silent truncation and not an invented payment.
5. D-5: an accepted reduction sets the approved-minute ceiling once. The money
   consequence is derived from minutes at approval; `wage_adjustment_paise` is
   only ever used for accepted bonus money, so a reduction can never be deducted
   twice.
6. Splits use cumulative differences, so `base + additional` always equals
   `hourly_amount(rate, total)` (1 min = 167 paise, 3 min = 500, never 501).

**Consequences.** Historical sessions keep `payable_minutes NULL` (never
backfilled). Cancellation compensation and reconciliation read the same
persisted ROUND_HALF_UP minutes instead of re-deriving them with an integer
floor. Any future policy change to what counts as payable time needs a new owner
decision, not a code edit.

## D-16-E — O2A structured evidence and the wage-floor setting (2026-12-27)

**Decision.** `hourly_session_events.evidence` (JSONB) carries strict,
allowlisted, immutable structured provenance for every hourly monetary
transition: session/assignment identities, original/proposed/approved minutes,
original/proposed/approved wages, monetary adjustment, hourly rate, policy
provenance, proposal and authorization identities and the paid/earned split. The
free-text `reason` is never the only record. Unknown keys are rejected in code
(`_provenance`), so evidence cannot drift into an untyped bag.

O1A: `WAGE_FLOOR_PER_HOUR_PAISE` is a typed, nullable integer setting owned by
Prompt 16. It is never derived from `WAGE_FLOOR_PER_DAY_PAISE` and no statutory
rate is invented. It is consulted **only** when a reduction is proposed: unset
means reductions fail closed (`wage_floor_not_configured`), while a full-wage
approval is never blocked. Tests use synthetic fixture values.

**Consequences.** An operator who wants hourly reductions must configure an
authoritative floor first. Adding a floor later never reinterprets an accepted
booking or an approved session.

## D-16-F — Additional-hours and attendance-correction ledgers (2026-12-27)

**Decision.** Two Prompt 16-owned ledgers, no table family duplication:

* `hourly_additional_work_authorizations` — one row per employer authorization
  of extra minutes on one session occurrence, carrying its own rate snapshot and
  funding tranche. The top-up occurrence identity is
  `topup:overage:{session_id}:{authorization_id}`; a static per-session key is
  insufficient because a second increment would reuse the first tranche's money
  and could not be released or refunded independently.
* `hourly_attendance_corrections` — append-only worker reports
  (`CLOCK_IN`/`CLOCK_OUT`), at most one `PENDING` per session/kind. A report never
  rewrites `clock_in_at`/`clock_out_at`; adjudication is Prompt 17 (O4A).

Both are runtime SELECT/INSERT/UPDATE with **no DELETE**, consistent with the
Prompt 02/03 append-only posture.

## D-16-G — Proposal expiry, TTL and audit identity (2026-12-27)

**Decision.**

* D-15: the durable `WAGE_PROPOSAL_EXPIRE` timer is the **single** writer of the
  `EXPIRED` transition. The HTTP response path refuses an expired proposal
  before mutating, so a `409` can no longer roll back the `EXPIRED` fact (the
  previous code wrote it and then raised).
* D-14: the TTL comes from `WAGE_PROPOSAL_TTL_SECONDS`; the hardcoded 12h is
  gone.
* D-13: one proposal namespace (`/work/wage-proposals/{id}/accept|reject`)
  dispatches on the persisted proposal's owner, so hourly proposals are no longer
  duplicated under a second route tree and no longer answer `not found`.
* D-11: hourly audit rows use `entity_type = 'hourly_session'`.
* D-17: the party read view never takes `FOR UPDATE`.

## D-16-H — Hourly scheduler wiring and the canonical reminder (2026-12-27)

**Decision.** `schedule_activation` schedules the hourly timers, so the handlers
are reachable (D-10). `SESSION_REMINDER` is activated as the **only** hourly
clock-out reminder (O5'); `HOURLY_CLOCK_OUT_REMINDER` stays a permanently
non-executable alias. Hourly no-show and approval-window timers keep the
`work_unit` entity and dispatch on the actual row kind, so no second action
identity is invented.

A running action is never cancelled by the transition it executes:
`approve(..., running_action_type=...)` skips the claiming action, which keeps
`ck_scheduled_actions_cancelled_state_coherent` true.

**Reported semantic conflict.** The canonical name is declared with owner `12`
while its only implementation is Prompt 16. The owner field is left untouched
(Pro06/12 provenance) and the implementation is recorded in `docs/SCHEDULER.md`
§16 rather than renaming a binding action identity.

**Observed adjacent risk — reproduced and fixed (Prompt 16 acceptance gate §2,
2026-12-27).** The risk was real, not theoretical: on the real engine a daily
auto-approval claimed by the scheduler and completed by `approve_day` failed with
`new row for relation "scheduled_actions" violates check constraint
"ck_scheduled_actions_cancelled_state_coherent"`. The shared scheduler call now
completes the executing row itself (`complete_locked`), and the work layer cancels
its timers with `skip=<running_action_type>`; `work/lifecycle.py::auto_approve`
passes its own action type. Daily behaviour is otherwise unchanged
(`tests/integration/test_work_daily.py`, 47 tests).

## D-16-I — A transition never cancels the action it is executing (2026-12-27)

**Decision.** A business transition that completes a scheduler row must not also
cancel that row. The scheduler's `complete_locked` writes the terminal state of
the executing action inside the same fence, and every work transition cancels
timers through `_cancel_timers(..., skip=running_action_type)`. `approve` accepts
`running_action_type` for exactly this purpose (hourly and daily share the rule).

**Why.** `ck_scheduled_actions_cancelled_state_coherent` forbids a row that is
both `completed` and `cancelled`. The constraint caught a genuine self-cancel
during this gate (§2) and the fix preserves the constraint rather than relaxing
it.

## D-16-J — Hourly cancellation while work is in progress holds the principal (2026-12-27)

**Decision.** An ESCROW cancellation of an hourly session that has clocked in but
not clocked out does not refund, does not pay a percentage of the funding cap and
does not invent an end time. The principal (and any funded additional-hour
tranche) is **held** (`held_for_work_in_progress`); the session stays `CLOCKED_IN`
and remains resolvable: a later clock-out plus approval pays the earned minutes
from the held principal and refunds the remainder with `ROUND_HALF_UP`.
Cancellation before clock-in refunds in full; after clock-out the earned minutes
pay immediately; after approval the obligation is untouched.

**Superseded in part by D-16-O (owner-approved hourly cancellation policy).** The
hold itself stands; the "no hourly compensation basis" stance no longer does.

**Undefined compensation basis (owner decision, not invented).** Part M defines
daily cancellation compensation percentages but no hourly equivalent. Prompt 16
therefore pays only *recorded* earned time and never a percentage of the funding
cap. The owner may later choose: (a) no hourly cancellation compensation beyond
recorded minutes (current behaviour), (b) an hourly percentage of earned minutes
with a defined base, or (c) a fixed goodwill amount bounded by D-14-01. D-14-01 is
preserved exactly and unchanged.

## D-16-K — `approve` is the single writer of accepted bonus money (2026-12-27)

**Decision.** Accepting a `bonus` wage proposal records the decision only. The
approval sums accepted bonuses into `wage_adjustment_paise` once; the acceptance
path never mutates money. A bonus tranche (`topup:bonus:{session}`) releases once,
independently of the overage occurrence tranches.

**Why.** The gate's bonus-plus-overage test exposed a real double payment: the
acceptance added the bonus to `wage_adjustment_paise` and approval added the
accepted total again (55 000 instead of 50 000 for a 40 000 base + 5 000 overage
+ 5 000 bonus session).

## D-16-L — A cancelled post-clock-out session still converges to a paid record (2026-12-27)

**Decision.** When cancellation has already settled the earned minutes of an
hourly session from its tranches, a later approval (manual or `AUTO_APPROVE`)
records the approval from what is already released: it never releases the same
principal twice, never fails with an internal capacity conflict, and reports
`payment_state = "SETTLED"` because the money has moved. Approval after a
cancellation is therefore idempotent and truthful.

**Why.** Before this rule, the approval that followed a post-clock-out
cancellation raised `capture_capacity_exceeded`, leaving the session permanently
`CLOCKED_OUT` with no approved amount even though the wage had been paid, and
leaving the auto-approval timer to retry forever.

## D-16-M — Hourly no-show reminder is armed, not just implemented (2026-12-27)

**Decision.** `schedule_activation` arms `NO_SHOW_REMINDER` for an hourly session
(`work_unit` entity) at the immutable snapshot deadline, exactly as it does for a
daily work day. The handler already supported hourly units, so the timer inventory
in `docs/SCHEDULER.md` §16 and the executed timer inventory now agree.

**Why.** The §7 inventory reconciliation found the documented "shift start + 2h
remind both parties" timer reachable for daily units only, so an hourly session
never reminded either party before the no-show cutoff.

## D-16-N — Hourly reads hide existence from non-parties (2026-12-27)

**Decision.** `GET /api/v1/sessions/{id}` answers `404` to any principal who is
not the assignment's worker or the job's employer, exactly like a session that
does not exist and exactly like the daily work-day read. Write paths keep their
explicit `403` role denials (an authenticated party acting in the wrong role).

**Why.** The hourly read previously answered `403`, which disclosed the existence
of a session the caller has no relationship with. §7 confidentiality requires the
daily contract's indistinguishable answer.

## D-16-O — Owner-approved hourly employer-cancellation guarantee (2026-12-27)

**Decision (binding).** An hourly session cancelled by the employer protects the
greater of the established earned base wage and a *guarantee* derived from the
frozen booking percentages. The reference is the immutable original contracted
base session value — accepted hourly rate × maximum contracted minutes, rounded
`ROUND_HALF_UP` at bootstrap into `hourly_sessions.computed_amount_paise` —
never bonuses or additional-hour top-ups.

| Moment of employer cancellation | Guarantee | Honour penalty |
| --- | --- | --- |
| more than 12 h (`cancel_free_window_hours`) before start | none — principal refunded | none |
| exactly 12 h before start | 25 % (`cancel_late_comp_pct`) | **none** (boundary equality is not "late") |
| less than 12 h before start | 25 % | existing `employer_late_cancel` rule |
| after trusted arrival (employer/admin-confirmed clock-in, or an in-radius arrival check, or independently adjudicated qualifying attendance) | 50 % (`cancel_after_arrival_pct`) | existing rules |
| after completion | full earned wages, no guarantee | existing rules |

The worker receives `max(earned_base_wage, guarantee)`; the guarantee is carved
only from the session's own **base** principal (never an additional-work
tranche), never beyond captured-and-available capacity, and never re-pays an
amount already released by an earlier settlement. Earned wages are never
refunded, reduced or replaced; the remainder of the base principal is refunded.
`ON_THE_WAY` is not a trusted arrival. A worker's self-report alone does not
establish the 50 % guarantee either. Trusted arrival is established only by an
employer/admin-confirmed clock-in, a verified in-radius arrival check, or
independently adjudicated qualifying attendance, under the applicable contract.
The current code implements the first two; adjudicated attendance is recorded
as a gap (see the attendance-adjudication note below) and does not yet establish
trusted arrival.

**Employer refusal does not block the worker.** An employer's refusal to confirm
attendance must not remove the worker's ability to dispute and establish
attendance through authorized evidence adjudication. Refusal is a signal, not a
veto. Disputes may be raised from `CLOCKED_IN`, so the worker can always reach
adjudication.

**Unresolved attendance.** When the session is clocked in but not clocked out,
the held-principal rule (D-16-J) still wins: an immediate percentage refund could
destroy a larger earned wage that is only fixed at clock-out. The guarantee that
*would* apply is recorded as append-only
`hourly_session_events` evidence (`employer_cancel_compensation_hold`) with the
protected amount, and the principal stays reserved for the earned obligation. No
minute is invented and nothing is force-settled. "Trusted arrival without
performed work" therefore settles through a resolved clock-out (one recorded
minute in the §3 regression): 20 000 paid, 20 000 refunded on a 40 000 session.

**Deferred approval consumes the hold.** At approval (manual or auto), the
protected base is `max(earned base, employer_cancel_compensation_hold guarantee)`,
released only from the session's own base tranche and never twice. Examples on a
40 000-paise base principal at the 50 % trusted guarantee (20 000):
earned 10 000 → protected 20 000 → refund 20 000; earned 20 000 → protected
20 000 → refund 20 000; earned 30 000 → protected 30 000 → refund 10 000.
These are covered by `tests/integration/test_work_hourly_provider_confirmation.py`
through provider confirmation, replay and ledger balance.

**RECORD_ONLY parity.** The same deferred guarantee applies to RECORD_ONLY. The cancellation
writes the guarantee as the immutable primary obligation. If approval later finds earned wages
above that amount, the excess is recorded as the same `cancellation_supplement` the cancel-time
path uses (single occurrence key, no growth of the immutable primary). Examples on a 40 000
base with a 20 000 guarantee: earned 10 000 → collectible 20 000; earned 20 000 → 20 000;
earned 30 000 → 30 000 (primary 20 000 + supplement 10 000). Covered by
`tests/integration/test_work_hourly_record_only_guarantee.py`, including declaration,
counterparty confirmation and replay. Before this fix the 30 000 case collected only 20 000.

**Attendance adjudication (gap).** Independently adjudicated qualifying attendance
does not yet feed the trusted-arrival check. It is not implemented, and no new
policy is introduced here; the owner must confirm the adjudication contract before
it is wired in.

**RECORD_ONLY.** The same policy is applied as an authorized obligation: the
cancellation transition writes an `ExternalPaymentRecord` (and the evidence
event) with `agreed_due_paise = protected`, marks the session `DUE`, and notifies
both parties. It performs no ESCROW operation and never claims that money moved.
`declare_external_payment` accepts that amount only when the append-only evidence
authorizes it and the record matches it exactly, and a later approval accepts the
dropped-to-the-wage mismatch only against the same evidence.

**Worker cancellations unchanged.** A worker-initiated cancellation keeps exactly
its existing protections (refund of the principal plus the existing
`worker_cancel` honour effect); no employer guarantee is created.

**No new engine.** The single settlement loop in
`app/modules/payments/cancellation.py` implements the policy; the percentages are
the frozen `terms_snapshot` values (no new configuration key), and daily work-day
cancellation is untouched.

**External launch dependencies (not code-completable).** This policy is a
product/commercial decision recorded here for the owner:
production **wage-policy review** (labour-law treatment of a percentage
guarantee that is not worked time, tax/GST treatment of cancellation
compensation, and its interaction with any statutory notice pay) and the
**regulatory review** of percentage cancellation compensation must be completed
before ESCROW is enabled live. Until then the guarantee runs only in the mock
provider and RECORD_ONLY modes used by the test and staging environments.

**Why.** Before this rule the engine paid no hourly cancellation compensation at
all (Prompt 16 D-16-J left the basis undefined and awaited the owner), so an
employer could cancel a funded hourly session minutes before the start for free.

## D-17-A — Financial disputes freeze; complaints never touch settled money (2026-12-28)

A `FINANCIAL` dispute may be raised only while the unit still has uncommitted
value and inside `DISPUTE_RAISE_WINDOW_SECONDS`; raising freezes the
uncommitted tranches (`ON_HOLD_DISPUTE`), moves the unit to `DISPUTED` and
cancels any pending `AUTO_APPROVE`. Once a unit is fully committed the amount
is contested through a `COMPLAINT` instead. A `COMPLAINT` never freezes,
rewrites a settled unit, or moves money: it is the only dispute kind available
after authoritative settlement, inside 72 h of `payment_settled_at` (the
boundary is closed exactly at +72 h, correction A). A complaint aimed at the
already-committed portion may coexist with an open financial dispute on the
same unit.

## D-17-B — The protected earned floor is never adjudicable (2026-12-28)

Adjudication splits only the *eligible* remainder: captured value above the
earned floor (finished/approved work, proven by the pre-dispute unit status).
The floor is released to the worker in full under every decision, including
`FAVOUR_EMPLOYER` and a 0 % split (owner example: 100000 captured, 60000
earned, contested 40000, SPLIT 50 % → worker 80000, employer refund 20000).
The worker percentage is applied once at unit level with HALF_UP rounding and
tranches are filled sequentially, so odd paise conserve exactly and the worker
share wins the odd paise first. Any floor the captures cannot cover is an
identified outstanding obligation, never silently reallocated from the
employer share.

## D-17-C — Decision identity is the intent hash, settlement moves on (2026-12-28)

Replaying a decision is identified by a hash of the decision *intent*
(decision, percentage, fault, frivolous flag, notes), derived before any
financial lock is taken. An identical replay returns the stored outcome
unchanged even after settlement progress has moved the snapshot; a conflicting
replay fails with `dispute_decision_conflict` and writes nothing. Decision
facts are enforced immutable by trigger and by narrowed column grants, and
`dispute_allocations` is append-only.

## D-17-D — Fault is explicit; Honour follows fault, never arithmetic (2026-12-28)

Every decision records `fault_finding` (`fault`/`no_fault`); a split never
infers fault, and fault must be attributed to a party (and to the loser side
for `FAVOUR_*`). `NEUTRAL` requires an explicit `neutral_worker_pct` when
money is adjudicable and can never attribute fault. Honour is applied only on
the fault path (loser −5, winner +2, suppressed for a frivolous raiser);
`frivolous` records the finding but never stacks on a stronger `dispute_lost`
deduction. A complaint decision moves no money and zeroes its allocations but
still applies fault Honour.

## D-17-E — Maker-checker at the manual-release threshold; conflict of interest (2026-12-28)

Exposure (or cumulative exposure inside the window) at or above
`MANUAL_RELEASE_APPROVAL_THRESHOLD_PAISE` requires a super_admin maker, leaves
the dispute `pending_checker` with nothing executed, and needs a *different*
super_admin to check and execute. The maker can never check their own
proposal. An admin who is a party, or whose `linked_user_id` is a party, is
conflicted out of deciding, checking and executing (`conflict_of_interest`).

## D-17-F — RECORD_ONLY adjudication waives balance, never agreed due (2026-12-28)

`agreed_due_paise` is a DB-immutable identity field (0005 guard) and the
totals equality is preserved by a new third component:
`confirmed_total_paise + balance_paise + waived_paise = agreed_due_paise`
(migration 0009). A valid decision moves the employer share from balance to
`waived_paise`; the worker share stays an identified outstanding obligation
(`ADJUDICATED_OUTSTANDING` on the dispute), and at zero balance the record and
unit become `WAIVED_BY_VALID_DECISION`. No ESCROW operation is ever created
for RECORD_ONLY units, and no zero-basis obligation is fabricated.

## D-17-G — Silence alerts, never decides; recovery grants no new window (2026-12-28)

`DISPUTE_RESPONSE_DUE` (+24 h) only notifies the counterparty and audits
`response_overdue`; `responded_at` is set by the first counterparty message
(raiser/admin messages never count). SLA 24/48 h alert, 72 h escalates and
alerts super_admins, and the daily 17:30 IST digest dedupes per business date
per admin. On resolution the unit is restored to its exact pre-dispute status
and its approval timers are re-armed anchored to the *original*
finish/clock-out instant — a dispute grants no fresh approval window, and the
re-arm happens only when no other financial dispute remains open.

## D-17-H — Suspended parties keep a confined dispute surface; support sees presence only (2026-12-28)

Suspended accounts authenticate through a restricted path confined to the
dispute surface (`dispute_evidence` purpose, dispute messages/evidence,
payment declare/confirm/contest/history); everything else still rejects them.
Evidence downloads are 60-second audited URLs (S3 requires a stored version
id); the support role is denied evidence content and its queue/detail
projection masks amounts, allocations and decision payloads — operational
presence only.

## D-17-I — Settlement time is authoritative, never decision time (2026-12-28)

`payment_settled_at` is stamped on a work unit only when its payment
dimension first reaches SETTLED through a provider-confirmed operation or a
counterparty-confirmed RECORD_ONLY receipt — never at decision time.
Migration 0009 backfills it only from authoritative CONFIRMED operations and
declarations; the dispute's own `settlement_status` aggregates every
adjudicated tranche leg (PENDING → PARTIALLY_SETTLED → SETTLED/OUTSTANDING)
via the durable `dispute:{id}:release|refund` occurrence identity.

## D-17-J — Evidence images are served only as sanitized derivatives (2026-12-28)

Owner decision OD-7 implementation (Prompt 17 final correction §2). Dispute
evidence uploads can carry EXIF GPS, device identifiers, timestamps, XMP/IPTC
and thumbnails. Before any cross-party signed URL is issued, the original is
re-encoded through Pillow (`app/core/images.py`): orientation is baked into
the pixels, all metadata segments are dropped, and the output is re-opened
and verified metadata-free. Bounds are fail-closed — 10 MiB input, 8192 px
per side, 25 MP, decompression-bomb warnings as errors, animated or
unsupported formats rejected — and any failure denies display
(`evidence_sanitization_failed`); the original is never a fallback. The
derivative lives at a deterministic `final/<sha256(file_id)>` key recorded
in `File.sanitized_storage_key`; the private original has no serving path
for any role (parties and adjudication alike receive the derivative).
Pillow is a direct runtime dependency (`>=13,<14`); CVE-2026-137940
(ImageMath only, never imported) is explicitly ignored in CI pip-audit
until a patched release exists.

## D-17-K — RECORD_ONLY cancellation excess is a supplemental obligation (2026-12-28)

Prompt 17 final correction §1, amending the D-16-O guarantee accounting. The
original primary obligation is an immutable identity and is never rewritten
to absorb a larger D-16-O guarantee. When the protected cancellation amount
exceeds the primary `agreed_due_paise`, the excess is a distinct durable
supplemental `ExternalPaymentRecord` (`kind=cancellation_supplement`,
occurrence key `hourly:{unit}:employer_cancel_supplement:{assignment}`) with
its own agreed/balance; declarations drain primary then supplement and must
total the full protected amount, confirmation settles the unit only when
every record's balance is zero, and disputes snapshot, allocate and waive
per record. Partial unique indexes keep exactly one primary per unit and one
record per occurrence; no ESCROW operation is fabricated for RECORD_ONLY.

## D-17-L — TEMPORARY security exception: Pillow CVE-2026-137940 (expires 2027-01-27)

Owner-approved temporary exception (2026-12-28), narrowing the open-ended
pip-audit ignore noted in D-17-J. This exception must never be reported as an
unconditional vulnerability-free audit: results are stated as
**PASS WITH ONE APPROVED TEMPORARY EXCEPTION**.

- **Package / affected version:** `pillow == 13.0.0` (locked from
  `pillow>=13,<14` in both `requirements.lock` and `requirements-dev.lock`).
- **Advisory:** CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9 (CWE-190, medium,
  published 2026-12-22), vulnerable range `<= 13.0.0`,
  `first_patched_version: none`.
- **Affected component / operation:** `PIL.ImageMath.eval` integer division
  and modulo on 32-bit operands (`INT32_MIN / -1`) traps with SIGFPE. No other
  Pillow subsystem is implicated.
- **Why no patched dependency:** verified against PyPI on 2026-12-28 — 13.0.0
  remains the latest stable release; no fixed version exists in the approved
  major line, and older 12.x releases carry additional CVEs fixed in 13.0.0
  (strictly worse). Upgrading within `>=13,<14` is impossible until upstream
  publishes a patched release.
- **Reachability assessment (static review, 2026-12-28):** the sole PIL import
  in the application is `app/core/images.py` (`Image`, `ImageOps`); "ImageMath"
  appears exactly once in app/scripts/tests — a docstring warning — and in no
  installed package, including Pillow's own modules outside
  `PIL/ImageMath.py` itself. No code path builds ImageMath expressions or
  reaches the affected arithmetic.
- **Existing mitigations:** sanitizer enforces allowlisted decoded formats
  (JPEG/PNG/WEBP) and rejects TIFF/animated/unsupported input at header stage
  before pixel decode; bounds are 10 MiB input, 8192 px/side, 25 MP, 12 MiB
  output; `DecompressionBombWarning` is an error; decoding runs in a worker
  thread; every output is re-opened and verified metadata-free.
- **Exception scope:** CI `pip_audit` remains `--strict` and suppresses only
  this exact CVE (`--ignore-vuln CVE-2026-137940`). Unsuppressed audits of
  both lockfiles (2026-12-28) contain this sole finding (exit 1); any other
  finding fails the audit job. Dependency auditing is not disabled.
- **Review deadline:** 2027-01-27 (30 days from approval). An expiry-guard
  step in the CI audit job fails the job after this date.
- **Mandatory removal:** as soon as a compatible patched Pillow is verified
  available, upgrade within the approved major version, regenerate both
  lockfiles, and delete the ignore. Renewal past the deadline requires a
  fresh owner approval recorded in a successor entry; silence is not renewal.

---

## Prompt 18 Decisions — Admin Console, Operations & Safety (2026-12-28)

Owner-approved implementation decisions for Prompt 18 (`0010_admin_ops`).

### D-18-A — Admin RBAC & Permission Extensions
- Extend `app/modules/admin_auth/permissions.py` with explicit server-side permissions while keeping unknown roles/permissions denied:
  - `JOBS_READ = "jobs.read"` (`support`, `moderator`, `super_admin`)
  - `JOBS_FORCE_CLOSE = "jobs.force_close"` (`moderator`, `super_admin`) — subject to cumulative-exposure maker-checker split
  - `USERS_READ = "users.read"` (`support`, `moderator`, `super_admin`)
  - `USERS_MODERATE = "users.moderate"` (`moderator`, `super_admin`) — suspension/restoration and user-report resolution
  - `DASHBOARD_READ = "dashboard.read"` (`support`, `moderator`, `super_admin`)
  - `RISK_READ = "risk.read"` (`support`, `moderator`, `super_admin`)
  - `RISK_MANAGE = "risk.manage"` (`moderator`, `super_admin`)
  - `DATA_REQUESTS_READ = "data_requests.read"` (`support`, `moderator`, `super_admin`)
  - `DATA_REQUESTS_MANAGE = "data_requests.manage"` (`super_admin`)
- Maker/checker semantics reuse `app/modules/admin_console/approvals.py`: `approvals.check()` revalidates the maker's current active/TOTP/role/permission state.

### D-18-B — Admin Force-Close Transition Identity
- The jobs state machine has no `admin` actor kind; `edge_for(Transition.CANCEL)` must **not** be bypassed or reused for admin force-close.
- Force-close executes through an admin-specific authorized transition path with its own audit occurrence event kind `ADMIN_FORCE_CLOSE`.
- Cumulative related-exposure threshold mirrors manual settlement: `related_assignment_id` + `OPERATIONS` values across `pending`/`approved`/`executed` (non-expired pending). Sub-threshold executions persist an approval row pre-marked `executed` (no checker).

### D-18-C — Restricted-Session Read-Only Views (OD-8 / E-10)
- Do **not** widen `Current` for suspended accounts.
- Expose restricted-session read-only views using `RestrictedCurrent` on `/work-days/{id}` and `/sessions/{id}` (reusing existing party-only service checks) so suspended phone-verified users can inspect dispute/wage context without gaining marketplace mutation privileges.

### D-18-D — Settings Write Surface Remains Read-Mostly
- `app/modules/admin_console/settings.py` `EDITABLE` stays constrained to `frozenset({"REQUEST_TTL_SECONDS"})`, and `public.admin_write_setting` remains the sole DML path. No expansion of `EDITABLE` or DML grants without an explicit owner decision.

### D-18-E — Safety, Reports & Blocks
- `user_blocks` already has bidirectional active exclusion in discovery (`_blocks_predicate`) and requests (`blocked_between`). Prompt 18 adds authenticated user block/unblock/list endpoints and user report submission (`user_reports`), plus admin moderation queues for `user_reports`, `risk_flags`, and `data_requests`.
- Reconciliation listing already exists at `GET /api/v1/admin/payments/reconciliation` and is reused/extended rather than duplicated.

### D-18-F — Unchanged Guardrails
- No new dependencies without approval.
- D-17-L Pillow temporary exception remains untouched (`PASS WITH ONE APPROVED TEMPORARY EXCEPTION`).
- Coverage floor stays 85% with unchanged CI config.
- `0009_dispute_adjudication` is the base revision for `0010_admin_ops`.

### D-18-G — Completion Decisions (baseline-corrected implementation)
Recorded after the clean Prompt 17 baseline was reproduced on the exact merged
tree (`ed8a656`: 928 integration / 623 unit / 1,551 full, 85.85% coverage,
72 application tables, head `0009_dispute_adjudication`) and the preserved
Prompt 18 draft was restored byte-identical.

- **Additional permissions.** `USERS_DELETE = "users.delete"` and
  `AUDIT_READ = "audit.read"` extend D-18-A, both `super_admin` only (G8:
  user delete and the audit viewer/CSV are super_admin surfaces). No other
  role gains them; unknown roles/permissions still deny.
- **No migration `0010_admin_ops` is required.** Verification against the
  `0009` schema showed every Prompt 18 write fits existing constraints:
  `WorkActor` already includes `admin` (job/work event `actor_type` checks),
  `jobs.cancelled_by` already allows `'admin'`, `admin_action_approvals.operation_type`
  is a free `String(64)`, and `user_reports`/`user_blocks`/`risk_flags`/
  `data_requests`/`audit_log`/`ai_suggestions` tables already exist. The
  application-table count therefore stays at 72 and the head stays `0009`.
- **Safety paths follow the normative M6/G9 shape**:
  `POST /me/blocks/{user_id}`, `DELETE /me/blocks/{user_id}`, `GET /me/blocks`
  (the preserved draft's `POST /blocks` body shape is superseded by Part M,
  which takes precedence). Reports stay `POST /reports` + `GET /me/reports`
  on `RestrictedCurrent` per M6/G9 wording; blocks stay on `Current`.
- **User lifecycle semantics.** Suspend sets `status='suspended'` with
  reason/actor/timestamp, revokes every live auth session, writes an audit
  row and queues the existing `account.suspended` notification type through
  the outbox. Restore returns the account to `active` when any role assignment
  is active, else `phone_verified`. Delete is a soft delete
  (`status='deleted'`, `deleted_at` set, sessions revoked) because every
  financial/identity FK is `RESTRICT`; it is refused with `409` while money
  is pending (held escrow principal, reserved/unconfirmed operations, or an
  outstanding external-payment balance for an assignment the user is party to).
- **Force-close semantics.** `mode='policy'` runs the E9 settlement exactly
  as employer cancellation does (earned wages protected, guarantee/compensation
  percentages carved from unearned funds). `mode='refund_all'` still protects
  established earned wages (M3: earned obligations are never forfeited by an
  admin choice) but pays no guarantee/compensation percentage; every remaining
  paise is refunded to the employer. Neither mode applies an Honour penalty:
  fault is not attributed by a force-close. Jobs with an open financial dispute
  are refused (`409`) because the dispute freeze owns their adjudication.
- **Dashboard honesty.** AI usage aggregates the real `ai_suggestions` table
  (count + `cost_estimate_paise`); scheduler lag counts overdue
  `scheduled_actions`; failed notifications count `notification_deliveries`
  in `failed`. Responses are cached in-process for 45 seconds using the
  injected clock (spec: 30-60s).

### D-18-H — Corrective Gate Supersessions (2026-12-28)

Recorded after the Prompt 18 corrective review. Where D-18-G claimed the
delivery fit the 0009 schema unchanged, the approved E-decisions require
explicit contracts; migration `0010_admin_ops` therefore exists (sole head,
no new tables) and supersedes D-18-G's "no migration required" bullet:

- **E-5 Option B.** Risk escalation persists an explicit `escalated` status
  (0010 CHECK) with its evidence; it is never an audit marker on a `reviewed`
  row and never auto-suspends. Review requires a reason.
- **E-10 / OD-8.** `auth_sessions.restricted` marks sessions minted only at
  suspended+phone-verified login. The marker is sticky across refresh rotation
  and account restore; ordinary auth rejects restricted sessions
  unconditionally, so an old restricted token can never gain ordinary
  privileges. (D-18-C's read-only views stand.)
- **E-12.** `reconciliation_items` carries an operational disposition
  (`acknowledged`/`investigated`/`resolved`) distinct from economic
  settlement; the legacy resolve endpoint stamps the same terminal state.
- **Dashboard cache.** The in-process cache is superseded by shared Redis
  (`mokama:admin:dashboard:v1:{role}`, 45 s TTL, role-isolated); cache failure
  degrades to fresh compute. The honesty aggregates are unchanged.
- **E-3.** `refund_all` force-close refuses (`409` with a structured
  settlement breakdown) whenever it would destroy protected earned/guarantee
  entitlement; positive-exposure force-close is super_admin-only maker-checker.
- **E-11.** User deletion is refused by a capture-based closure-blocker
  inventory (held principal, in-flight operations, record-only balances,
  live assignments, open disputes) evaluated before any mutation.
- **Audit export.** CSV export requires recent TOTP plus a mandatory reason,
  is explicitly bounded and all-or-nothing, and audits itself
  (`admin.audit_log_exported`); snapshots stay out of the CSV (interactive
  viewer only) and the formula-injection guard is retained.
- **Appeal timers.** `HONOUR_APPEAL_OVERDUE` scheduling reads the registered
  `HONOUR_APPEAL_SLA_SECONDS` setting (no hardcoded 72 h); historical timers
  are restored by the D-15-08-pattern reconciliation command, never by
  resurrecting terminal actions.
- **Runtime grants (§17).** 0010 issues no GRANTs: migration-created tables
  already carry table-level `mokama_app` privileges (0003), verified on a
  fresh-install scratch database and by a permanent real-role test. No
  `0011` grant migration is required.

### D-18-I — Final Closure: Restored E-14, Suspended Read-Back, §14, Grant Narrowing
Supersedes D-18-H's runtime-grants bullet and resolves the previously
blocked-on-policy safety items with the owner's restored values:

- **E-14 restored.** The safety-report catalogue is closed at
  `unsafe_workplace|harassment|violence|wage_theft|fraud|other` (unknown
  values get the standard validation envelope). Urgency is server-derived
  and persisted (`user_reports.urgent`, migration `0011_safety_report_urgency`,
  sole head, guarded downgrade): `unsafe_workplace` and `violence` are always
  urgent; `harassment` is urgent only with `immediate_danger=true`;
  `wage_theft`/`fraud`/`other` are ordinary. The client cannot downgrade —
  a client-supplied `urgent` field is refused. The optional evidence note
  caps at 2000 characters; no safety-upload purpose was added and
  dispute-evidence authorization is not reused. Ordinary quota is **10 newly
  accepted ordinary reports per account per Asia/Kolkata calendar day**
  (account-level across roles), enforced transactionally (advisory lock plus
  in-transaction count): exhaustion returns `429 RATE_LIMITED` with
  `retry_after` and `{reason, limit, day, scope}` details; idempotent replays
  and rejected submissions consume nothing. Urgent reports bypass exhaustion,
  are never silently discarded, appear immediately in the authorized support
  queue, and write a `user_report.urgent` audit in the same transaction.
  Reporter identity is masked in admin queues unless the caller holds
  `USERS_MODERATE`; distinct incidents about the same subject/category stay
  reportable (no duplicate window). Blocking/unblocking has no daily quota;
  self-block and self-report stay refused; a report never changes Honour,
  suspension, money or employment automatically.
- **Suspended notification read-back.** A suspended phone-verified user who
  re-authenticates into a restricted session (D-18-H) may read a strictly
  allowlisted inbox projection: `SUSPENDED_READABLE_TYPES` (24 types) covers
  suspension/account standing and recovery security, earned-wage and payment
  outcomes (including external-payment declarations/responses and
  cancellation compensation), payout/KYC status, hold-expiry and
  funded-booking notices, concluded-booking outcomes, dispute updates, and
  honour changes/appeals. The mapping is positive and closed — solicitation,
  discovery, matching and live-work negotiation types are absent, and future
  types stay invisible until allowlisted. It is wired only into the three
  inbox endpoints via `RestrictedCurrent` (list/mark-read/mark-all filtered
  in SQL, so pagination and unread counts disclose nothing excluded and
  direct-ID access to an excluded notice is a plain 404); preferences and
  the stream stay on `Current`, which is not relaxed globally. The
  projection follows the session: restricted sessions keep it after account
  restoration; only a fresh ordinary login regains the full inbox.
- **§14A masked phone search.** Exactly four numeric suffix digits
  (pattern-validated; fewer/more/wildcard/non-digit input is refused 422
  before the handler). Per-admin centralized rate limit (30/60 s, fail
  closed, `admin_phone_search` policy), literal LIKE escaping, bounded
  pagination with `has_more`, masked projection. The search writes an
  actor-attributed audit carrying only `{search_type, result_count,
  has_more}` — the raw suffix never enters audit snapshots; access logging
  is disabled in-process (`access_log=False`) and in the Docker CMD
  (`--no-access-log`) so request URLs never reach ordinary logs.
- **§14B** needed no change: only `REQUEST_TTL_SECONDS` is HTTP-editable
  through the existing `admin_write_setting` SECURITY DEFINER allowlist
  (D-18-D stands).
- **§14C data requests.** The queue list and updates are super_admin-only
  (`DATA_REQUESTS_MANAGE`). The only transition is start-processing
  (`requested -> in_progress`, audited, idempotent; a conflicting second
  start returns `409 data_request_not_startable` and the row lock serializes
  racers). Completion/rejection tokens are not in the contract; there is no
  export, deletion or anonymization — Prompt 20 remains processing owner.
- **Block creation terminates pending requests.** Creating a fresh block
  terminates every still-PENDING request between the pair in the same
  transaction through the existing Prompt 12 edges: an employer-blocker
  withdraws (`request.withdrawn:blocked`), a worker-blocker rejects a live
  offer (`request.rejected:blocked`, measured exactly like a manual reject)
  or expires an already-due one (`request.expired:blocked`); expiry timers
  are cancelled and honest outbox notices queued to the other party. Lock
  order (worker profile -> jobs -> requests, id-ordered) mirrors
  accept/reject/expire, so block-vs-accept races serialize on PostgreSQL row
  locks with exactly one outcome; accepted bookings, assignments,
  reservations, confirmed wages, disputes and evidence are never touched.
  Terminal states are immutable and unblocking never revives a terminated
  request.
- **Runtime grants (supersedes D-18-H's last bullet).** Inside still-unmerged
  `0010`, `risk_flags` and `reconciliation_items` now carry table-level
  `SELECT` plus exact column-scoped INSERT/UPDATE grants for `mokama_app`
  and no DELETE: the runtime may insert fresh rows and advance lifecycle
  columns (review/disposition stamps and status) but cannot rewrite original
  evidence (score/details/type/tranche identity) or delete rows.
  `auth_sessions` retains table-level `arwd` (the session lifecycle needs
  it). Verified on freshly rebuilt databases: single head
  `0011_safety_report_urgency`, 72 application tables, clean `alembic check`,
  exact column-privilege matrix, and the permanent real-role suite.


## D-16-P — Attendance findings: explicit, attributable, independently checked (2026-12-29)

**Owner-approved attendance design (amended).** A hourly employer cancellation is
protected by attendance only through an explicit, authorized adjudication finding.
Migration `0012_hourly_attendance_findings` adds the append-only table
`hourly_attendance_findings` (one row per finalized finding) before `0013_ai_module`.
No merged migration is modified.

- **Trusted arrival** for employer-cancel protection is established only by: employer-
  confirmed attendance; authorized admin-confirmed attendance; a valid server-verified
  in-radius arrival under the approved location policy; or an explicit, authorized
  adjudication finding that qualifying attendance occurred at or before cancellation.
- **Insufficient on their own:** ON_THE_WAY, worker self-report, unverified coordinates,
  employer silence, merely raising a dispute, generic FAVOUR_WORKER decisions, generic
  admin comments and AI outputs. Attendance is never inferred from an unrelated decision.
- **Employer refusal** to confirm attendance does not remove the worker's route to
  establish attendance through authorized evidence adjudication.
- **Authority:** `propose` requires the disputes permission with recent TOTP at the HTTP
  boundary; the maker is recorded and COI-blocked when the admin is a party or linked to a
  party (`AdminUser.linked_user_id`). A financially effective finding requires an
  independent active super-admin checker, maker ≠ checker. Rejected or expired proposals
  never block a fresh one.
- **Binding:** a finding is bound to one cancellation occurrence, one session and one
  assignment. Acceptance refuses a stale `material_digest`. Evidence refs are 1–20 short
  opaque references with no URLs. Qualifying arrival must be before cancellation and
  inside the arrival window.
- **Money effect** (`determination` × state): negative finding → `none_negative`; not
  cancelled → `none_not_cancelled`; settled → `none_settled_review` (settled money is
  never reversed; surfaced for existing review); ESCROW held → protected floor
  `max(earned, guarantee)` through the existing hold path; RECORD_ONLY →
  `record_only_topup` via `ensure_protected_obligation` (incremental supplement only).
- **Execution** is idempotent (`idempotency_key = hourly_attendance:{session}:{approval}`),
  executes exactly once or changes nothing, and is audited. Finalized rows are immutable
  (trigger, SQLSTATE 55000); `mokama_app` has SELECT and INSERT only.
- **Errors** use the standard envelope. Reads return privacy-safe projections only.
- **Not invented:** no timestamps, worked minutes or wages are fabricated; no waiver
  mechanism is created; no new recovery mechanism; no AI participation in any decision.

Scope limits recorded honestly: the attendance tests are executed, but a full 18-item
requirement list is not held in the repository (see `docs/ATTENDANCE_EVIDENCE_MAPPING.md`).

## D-16-Q — Attendance corrections from gap closure: arrival confirmation and finding provenance (2026-12-29)

Two defects were found by executed gap tests and fixed with their regression tests.

- **Arrival gate.** An hourly employer cancellation's trusted arrival is established by an
  explicit employer or admin confirmation (`clock_in_confirmed_by` and `clock_in_confirmed_at`),
  as for daily work, or by the other routes in D-16-O. Any admin or employer `CLOCKED_IN` event
  is no longer sufficient. Dispute outcomes, including generic FAVOUR_WORKER decisions, and
  cancellation side effects never establish arrival.
- **Finding provenance.** Migration `0012` (unmerged on this branch) gains a BEFORE INSERT
  trigger. A finding is accepted only when its approval is executed, for this operation, session,
  assignment, maker and checker, with an active super-admin checker and maker ≠ checker. The
  restricted role's INSERT privilege therefore cannot create an unapproved finding.

**Waiver reachability (owner question, requirement 31).** Dispute waivers on service-created
RECORD_ONLY obligations are structurally zero, because the protected entitlement equals the
agreed obligation. A positive waiver is not reachable through the attendance sequence. This is
proven by execution, not assumed. Positive-waiver identity is covered only by labelled
database-fixture evidence. No waiver mechanism, financial policy or dispute eligibility was
changed.

Evidence: `docs/ATTENDANCE_EVIDENCE_MAPPING.md`.

## D-19 — AI module foundation: database-authoritative budget, draft-only outputs (2026-12-29)

Status: implemented foundation. Not a complete AI rollout; see "Open" below.

- **Default off.** `AI_ENABLED=false`. `AI_DISABLED_FEATURES` switches single features off without a
  deploy; unknown names fail at startup. A disabled feature returns `AI_UNAVAILABLE` (HTTP 503),
  and the caller presents the manual fallback.
- **Money.** Integer micro-INR for AI cost and budgets; INR only; IST month periods from the
  injectable Clock. Actual authorised provider expenditure is ₹0; the monthly ₹2,000 budget and
  per-feature limits (STT ₹700, TTS ₹800, job parsing ₹300, dispute summaries ₹200) are simulated.
- **Price versions** (`ai_price_versions`, migration `0013_ai_module`). Immutable. Exclusive expiry
  at `2027-01-01T00:00:00+05:30`, documented as a MoKama internal safety boundary (not a
  Sarvam-supplied timezone). Overlaps per provider, model and feature are refused by a trigger under
  an advisory lock. Selection fails closed on none or ambiguous matches. Introductory Sarvam-105B
  rates: ₹10 input, ₹0.25 cached, ₹25 output per 1M tokens. Cached input is never rounded to zero and
  never assumed discounted. Rounding is conservative (ceiling on the aggregate).
- **Database-authoritative admission** (`ai_budget_counters`). Counters are locked in a fixed order;
  `committed + reserved <= limit` is enforced by a CHECK, so an overspend cannot be committed even if
  application code is bypassed. A reservation holds the admitted price version and IST period;
  later price changes never re-price it.
- **Attempts and UNKNOWN.** A durable attempt row is committed before any provider call. At most one
  attempt may be in flight per reservation (partial unique index). Only a provably unsent failure
  releases capacity. A timeout, a lost response or usage above the reservation becomes UNKNOWN.
  UNKNOWN stays inside `reserved` (`unknown <= reserved`), is never auto-released, and is cleared only
  by an authorised reconciliation (`committed` with billing evidence, or `released` when the provider
  evidences nothing billed). No public route exposes reconciliation yet.
- **Outputs are drafts.** Strict Pydantic parsing with `extra="forbid"`; no repair-by-guessing.
  Invalid output yields the manual fallback, and the usage is still charged. Job parsing returns a
  draft only and never persists a job (only the confirmed `POST /jobs` path does).
- **Risk flags are human-review only.** `AIRiskFlag.review_only` is a literal `True`. No automatic
  suspension, rejection, Honour deduction or wage restriction exists or may be added without a new
  decision.
- **Model input.** `sanitize_for_model` masks phone numbers (including unprefixed Indian mobiles),
  Aadhaar- and PAN-shaped IDs, long bank-like numbers, IFSC, e-mail, URLs and signed links. It
  refuses EXIF-like metadata. It re-scans after masking and fails on any residue. The shared
  `mask_phone_in_text` helper, which masks only `+`-prefixed numbers, is a known gap and is not
  changed here.
- **Providers.** Deterministic fakes only. A `NotSentError` is the sole path to a release. No live
  Sarvam call exists in this repository state. The real adapter needs owner-supplied credentials and
  spend approval.

**Open (not implemented in this foundation):** STT and TTS pipelines, including safe audio
validation and deletion, dispute assistance, duplicate detection, feedback and evaluation storage,
admin usage and cost reporting, consent and retention enforcement for AI purposes, the reconciliation
route, the AI_UNAVAILABLE error catalogue entry, and the 40-case inventory. Each is a separate
workstream; none is claimed complete.

## D-19-A — Attendance read authorization: disputes.manage only (owner-approved 2026-12-29)

- Attendance findings, the proposal list and every sensitive projection of them require
  `disputes.manage` (moderator and super-admin). Support, which holds only `disputes.read`, is
  refused with 403 on the attendance reads and decisions.
- The dispute projections are checked so that attendance data cannot leak indirectly. Support
  receives the masked dispute view, which has no timeline, no payment operations, no allocations
  and no decision payload. The support queue uses the same masked view. Parties receive no
  `work_events`. Moderator and super-admin timelines may show finding-authored events, because they
  hold `disputes.manage`.
- Existing party-facing information and the authorized dispute-response capabilities are unchanged.
- Verified by `tests/integration/test_attendance_read_projections.py` (4 tests, ASGI and service).
- Shared phone masking was corrected separately (`fix(redaction)`): unprefixed and space-separated
  Indian mobile forms are masked in free text. Known trade-off: a bare 10-digit paise value that starts
  with 6–9 (₹6–10 crore) is treated as a phone number.

## D-19-B — UNKNOWN AI reservation reconciliation route (owner-approved with safeguards, 2026-12-29)

- Route: `POST /api/v1/admin/ai-accounting/reservations/{reservation_id}/reconcile`. It is a distinct
  path section (`ai-accounting`), granted only to `super_admin` by the new permission `ai.reconcile`.
  The existing `ai` section (`/admin/ai/usage`) keeps its current moderator reach unchanged.
- Recent TOTP at the dependency boundary and again inside the mutation transaction. A revoked session
  or stale TOTP is refused before any accounting write.
- Idempotency-Key required, bound to principal, route and request fingerprint. A replay returns the stored
  response; the same key with a different body is refused (`IDEMPOTENCY_KEY_REUSED`).
- Mandatory reason; mandatory `evidence_kind`, which must match the decision:
  `committed` requires `PROVIDER_BILLING_RECORD` and an exact `actual_micro_inr` within the reservation;
  `released` requires `PROVEN_NOT_BILLED` and no amount. Any mismatch is a 422 with no write.
- Evidence reference (`evidence_ref`, opaque, max 200 characters) is recorded in the mandatory audit row
  (`ai.reconcile_unknown`), not in a new column, so no migration is needed.
- Reconciliation is accounting, not a provider call, so it works while `AI_ENABLED=false` or a feature is
  disabled. Disabling AI must never strand UNKNOWN capacity.
- Evidence-kind taxonomy (`PROVIDER_BILLING_RECORD` commits authoritative verified expenditure;
  `PROVEN_NOT_BILLED` releases only on reliable proof of no charge) is **owner-approved with safeguards**
  (see D-19-D for the full policy). Not sufficient for release: timeout, lost response, missing callback,
  outage, age, rollover, price expiry, admin assumption or unverified free text.
- Safeguards in `app/modules/ai/reconciliation.py` (commit `f8f723a`): evidence reference must be an opaque
  identifier (no scheme, path or whitespace); an authoritative charge above the reservation is preserved as a
  durable discrepancy and never clamped; identical replay is inert, conflicting replay is refused; the decision
  audit records before-and-after state, counters, price version and financial effect.
- Verified by `tests/integration/test_ai_reconciliation_http.py` (11 tests) and the route matrix in
  `tests/integration/test_admin_security.py`.

## D-19-C — Replayed AI reservation keys must match the original intent

- A replayed `reserve` with an existing key now also checks provider, model and worst-case bound. The
  bound is recomputed under the reservation's stored price version, so the original reservation is
  reproduced exactly without a schema change. A mismatch is `Conflict(reservation_key_reused)`.
- Defect found by `test_same_key_conflicting_bound_is_refused_not_silently_replayed`, which failed before
  the fix (commit `7b130c6`).

## D-19-D — Owner-approved AI copy, reconciliation evidence policy, and the 0013 identity column

**Status:** owner-approved on 2026-12-29 (Prompt 19 owner decisions). Recorded here so the approvals and
their limits are traceable.

1. **`ai.unavailable` copy.** The approved text is used verbatim for `en`, `hi` and `or`, and recorded as
   owner-approved interface copy. It is **not** native-language evaluation or verified translation evidence.
   No Odia or Hindi example has been AI-generated or machine-translated. Native-authored examples remain
   labelled as such only when the owner supplies them.
2. **Reconciliation evidence kinds (D-19-B).** `PROVIDER_BILLING_RECORD` commits authoritative verified
   expenditure. `PROVEN_NOT_BILLED` releases only on reliable proof of no charge. Both require durable
   attributable references, binding to reservation, provider, model, attempt and price version, recorded
   admin, reason, decision, timestamp and financial effect, before-and-after provenance, immutable audit
   (`audit_log` is `SELECT, INSERT` for `mokama_app`), in-transaction reauthorization, no raw credentials or
   billing documents in logs, survival beyond idempotency expiry, inert identical replay, refused conflicting
   replay, and availability while AI is disabled.
3. **Unexpectedly high authoritative charge.** Never clamped. The discrepancy is preserved as an audit row,
   the reservation stays UNKNOWN, and new admissions are refused (`open_discrepancy`) until an authorized
   process resolves it. No automatic resolution exists; the resolution path is a policy gap recorded in the
   tracker.
4. **Migration 0013 edit (rationale).** `intent_fingerprint text NOT NULL` with a 64-hex CHECK was added to
   `ai_reservations` by editing `0013_ai_module.py` in place. This is permitted because `0013` is unmerged on
   this branch only (origin commit `ee67d11`, not on `main`). The edit is not a change to a merged migration.
   No financial schema change was mixed into `0013`. Migration and ORM parity are verified by `alembic check`
   (see the tracker).
5. **Request identity (Prompt 19 §3).** The reservation key is scoped to account, feature and client key
   (SHA-256), and the raw key is never stored. The intent fingerprint covers feature, provider, model,
   resource, sanitized text and generation parameters, so different content is never bound to a key even
   when cost, attempts and bound are equal.

Not approved and not implemented: any automatic release, any clamping of authoritative charges, any
recovery of settled money, any new financial authority.


## Prompt 19 closure entries (2026-12-29)

6. **0012 provenance trigger edit (commit `2fbd53f`).** The attendance approval-provenance trigger in
   `0012_hourly_attendance_findings.py` was corrected so a financially effective finding is bound to its
   approved payload: determination, arrival, dispute and digests must match `approved_payload`. The change
   is an edit to the unmerged `0012` on this branch, not to a merged migration. Evidence:
   `tests/integration/test_work_attendance_approval_provenance.py` (2 passed) fails on the pre-fix trigger
   and passes on the corrected one. No ordinary UPDATE or DELETE of finalized evidence was introduced.
7. **Attendance rows 16 and 18 (commit `09d51a3`).** Row 16 is executed as `mokama_app` through ASGI
   (`test_work_attendance_restricted_runtime.py`). Row 18 is the migration drill
   (`test_migration_0012_attendance_drill.py`, 2 passed). Part 1 row 17 is reconciled to PASS using the
   executed mismatched-dispute refusals (`test_work_attendance_dispute_binding.py`, 2 passed).
8. **Discrepancy resolution mechanism (supersedes item 3 of the 0013 entry).** The owner authorized a durable
   resolution path. Outcomes are `VERIFIED_ACTUAL_CHARGE`, `VERIFIED_NOT_BILLED`,
   `VERIFIED_CORRECTED_CHARGE` (append-only, linked to the discrepancy and evidence) and `UNRESOLVED`
   (keeps exposure and the admission block). Each outcome is proposed by a super-admin maker and executed
   only by a different super-admin checker through `AdminActionApproval`, with recent TOTP, reauthorization in
   the mutation transaction, idempotency and mandatory audit. Economic effect:
   - `committed + overrun` grows by exactly the authoritative amount; committed takes capacity first.
   - The budget CHECK is not weakened. Overrun is a separate, explicitly represented column.
   - Only the relevant reservation is settled. Unrelated UNKNOWN and blocks are untouched.
   - Acknowledgement (`UNRESOLVED`) is not economic resolution.
   - Pending, rejected, expired or stale proposals change no balance. Material changes after a proposal
     invalidate execution.
   - Nothing is classified as a refund, and no approved budget is raised automatically.
   The `0013` change adds two additive columns (`overrun_micro_inr`, `authoritative_micro_inr`) and their
   CHECKs. This is permitted because `0013` is unmerged on this branch and the owner approved additive AI
   accounting. Evidence: `tests/integration/test_ai_discrepancy_resolution.py` (13 passed) and
   `tests/integration/test_ai_discrepancy_http.py` (6 passed), including the mandatory 2,000 INR example.
   Migration drill on `mokama_migrations_test` covers guarded downgrade refusal with populated money.

## D-19-E — Rolling 60-minute quotas for TTS and AI feedback (owner decision, 2026-12-29)

- Daily quotas keep Asia/Kolkata calendar-day boundaries. TTS (60 per account) and AI feedback (60 per
  account) use a **rolling 60-minute window**, not a fixed clock hour, so there is no effective double
  allowance at an hour boundary and midnight does not reset them.
- Implementation: one Redis sorted set per account and policy, scored in milliseconds. Expired entries are
  removed atomically before the limit check. `Retry-After` is the exact ceiling wait until the oldest
  charge leaves the window. Replay of the same operation is a no-op. A refund removes only its own
  member.
- `window_bounds` refuses any window other than `ist_day`. The earlier fixed-hour assertion
  (`test_hour_window_is_the_ist_hour`) is superseded by a refusal test. No other quota or monetary budget
  changed.
- Evidence: `tests/integration/test_ai_rolling_quota.py` (13 passed, real Redis), covering exactly 60
  permitted, the 61st refused, no midnight reset, capacity returning at the exact 60-minute mark, a burst
  freeing together, `Retry-After`, 80 concurrent requests admitting 60, replay, scoped refunds and stale
  refunds, account isolation, and fail-closed behaviour when Redis is unavailable.

## D-19-F — Sarvam HTTP adapter contract, failure policy and proposed product bounds (2026-12-29)

- Approved models only: `saaras:v4`, `bulbul:v3`, `sarvam-105b`. No automatic substitution. `bulbul:v4-flash`
  is not used. Endpoints, fields and response shapes were re-checked on the official reference pages on
  2026-12-29 (`docs/ai/SARVAM_PROVIDER_CONTRACT.md`).
- **Billing classification.** Only failures proven before the first byte is written are `NOT_SENT`: DNS or
  connect failure, connect timeout, pool timeout, local input refusal, and a deadline that has already
  passed. Every other outcome is `UNKNOWN`: write or read timeouts, lost responses, all received HTTP
  errors (including 401, 402, 403, 429, 5xx), malformed or oversized bodies, missing usage, and cancellation
  after submission. An `UNKNOWN` reservation stays protected and is never blindly retried.
- **Retries.** Only `NOT_SENT` failures are retried, at most `max_attempts` (default 2, maximum 3). Each wire
  attempt is preceded by a durable attempt hook. A retry that would pass the deadline is not made.
- **Product bounds (PROPOSED, owner to confirm).** TTS decoded audio <= 8 MiB and response <= 12 MiB; STT
  transcript <= 20,000 characters and response <= 256 KiB; LLM content <= 16,000 characters and response
  <= 256 KiB; LLM output ceilings 512 tokens (job parse) and 768 tokens (dispute summary); reasoning
  `medium`, the documented default. Provider limits used as stated: STT 30 s, 6 MiB, 48 kHz, 2 channels;
  TTS 2,500 characters.
- **Voices and locales.** Only `shubh` is approved for TTS, the documented default. Widening the voice list
  needs owner approval. Locales are `en-IN`, `hi-IN` and `od-IN` (Odia is `od-IN`, never `or-IN`).
- **Usage.** STT is billed on the validated WAV length, rounded up. TTS is billed on the characters sent.
  LLM cached input is not reported on the documented contract, so every prompt token is charged at the
  full input rate. A missing usage object is `UNKNOWN`.
- **Circuit breaker (proposed thresholds, not HTTP-editable).** Opens after 5 consecutive failures; 60 s
  cooldown; one probe with a 30 s lease; stale results ignored; fail closed when Redis is unavailable.
- **Admission.** Kill switches are checked first, then price admissibility at the exclusive internal cutoff
  `2027-01-01T00:00:00+05:30`. No expenditure is admitted after it. Non-AI functionality is unaffected.
- **Open items (not verified; not implemented as fact):** the `reasoning_effort` enum values; the `usage`
  field names on the chat page; the inner `json_schema` keys (`name`, `schema`, `strict`); whether the
  `usage` object reports cached tokens.
- Evidence (collected node counts): `tests/unit/test_sarvam_transport.py` 30, `test_sarvam_adapters.py` 37,
  `test_sarvam_llm.py` 35, `test_sarvam_admission.py` 7, `tests/integration/test_ai_circuit_breaker.py` 12.
  See `docs/PROMPT_19_IMPLEMENTATION_STATUS.md` for the executed results.

### D-19-F (owner approval addendum, 2026-12-29)

The owner approved the proposed bounds above, with these settled points. Where this addendum and the
text above differ, this addendum governs.

- **Limits approved.** TTS decoded audio 8 MiB. The limit applies to both the encoded HTTP response (with
  base64 and JSON overhead) and the decoded output. STT transcript 20,000 characters. LLM output 16,000
  characters. Job parse maximum output 512 tokens. Dispute summary maximum output 768 tokens. Stricter
  provider limits apply where stricter. Authoritative details are never silently truncated. Oversized or
  incomplete responses are refused safely and the manual fallback is kept. Truncated structured output is
  rejected.
- **Reasoning.** Job parsing and dispute summaries send `reasoning_effort: null` (JSON null, never the
  string `"null"`, never omitted). Reasoning is disabled. If an endpoint conflict is found, it is reported and
  the call fails closed. Open conflict: the V1 page gives `low` as the default in one place and `medium` in
  another, and the chat page recommends V2. The adapter stays on V1, fails closed, and the owner has not yet
  decided between V1 and V2.
- **Usage.** `prompt_tokens`, `completion_tokens` and `total_tokens` are all required. Missing, null,
  negative, non-integer or contradictory usage is never a free call. Reported expenditure is never reduced
  silently.
- **Structured output.** Strict `json_schema` is used where supported, with independent strict application
  validation. The output parser is not relaxed.
- **Retries.** Transport retries never create an extra billable submission. Retries happen only for proven
  safe outcomes. Uncertain writes, lost responses and read timeouts are never blindly repeated. Deadline,
  attempt count, consent, kill switch, price, reserved capacity and provenance are verified before every new
  submission.
- **Voice.** `shubh` is the only enabled Bulbul v3 voice. The list stays configurable for future approved
  voices. No client-selected provider voices. No automatic fallback to Bulbul v4 Flash. Locale mapping:
  `or`→`od-IN`, `hi`→`hi-IN`, `en`→`en-IN`. Application language identifiers are preserved. Mocked tests make
  no native-speaker quality claim.
- **Model output.** Model output is untrusted. Independent application validation rejects unexpected fields,
  malformed JSON, invalid wages, unsupported dates and unauthorized instructions before any mutation. No
  automatic job publication, dispute action or financial action.
- **Voice-assisted employer flow.** Employer → consent → STT → sanitise → parse → editable draft → human
  review. No automatic job creation or publication. No employer wage or date change without confirmation. No
  raw audio or transcript persistence. STT and parsing reservations are separate. No automatic STT re-charge
  after a parse failure. Manual fallback is kept.
- **Pending.** WebM and M4A decoding needs a focused dependency proposal and owner approval. No hand-written
  container parsers. WAV is the only supported STT container until then.

### D-19-H — Sarvam V2 approved; async job-parse integration (owner decision, 2026-12-29)

- **Endpoint.** `POST /v2/chat/completions` with model `sarvam-105b` is approved. It supersedes the earlier
  V1 selection in D-19-F. V1 is legacy and is never used. There is no automatic fallback between endpoints,
  and no automatic model substitution.
- **Unchanged.** Model, financial controls and feature scope. Explicit `reasoning_effort` JSON `null`.
  Output ceilings 512 (job parse) and 768 (dispute summary). Strict `json_schema` plus independent
  application validation. Validated token accounting, with no cache discount assumed.
- **Accounting.** Usage must carry `prompt_tokens`, `completion_tokens` and `total_tokens`, with
  `total = prompt + completion`. Cached and reasoning token details are not documented on V2. Expenditure is
  therefore conservative, and nothing is double-counted.
- **Retry state machine (verified, not changed).** `RESERVED` → `SUBMITTING` → proven pre-send failure →
  `RESERVED` while an authorised attempt remains → `SUBMITTING` → success or UNKNOWN. A final proven-unsent
  failure releases only the remaining reserved exposure. `begin_attempt` keeps its `reserved` guard.
- **Release rule (extended).** `release_unauthorised` may release a `reserved` reservation whose attempts
  are all `failed_before_send`. Any in-flight, succeeded or UNKNOWN attempt still blocks release.
- **Production wiring.** The job-parse route uses an async provider from `app.state.llm_provider`. The
  lifespan builds it from settings (`LLM_PROVIDER=sarvam` with `LLM_API_KEY`). An injected provider is kept.
  With no configuration the route fails closed, and no fake is substituted silently.
- **Scope of this decision.** Job parsing only. Speech-to-text, text-to-speech and the voice-assisted flow
  are not part of this change.

## D-19-I — Owner-approved quota, budget and STT policy (recorded 2026-12-29)

Owner-approved policy for Prompt 19 Batch 19C-1 and the later AI batches. Limits are enforced in code and in the database.

- **STT (saaras:v4):** 20 requests and 300 audio seconds per account per IST day; 1 active request per account; 16 active globally. Charged from validated WAV frames, rounded up to whole seconds.
- **Job parsing:** 30 per employer per IST day.
- **TTS (Bulbul v3):** 60 per account per rolling hour.
- **Dispute summaries:** 20 per authorised administrator per IST day; 1 in flight per dispute.
- **AI feedback:** 60 per account per rolling hour.
- **Monetary budgets** are database-authoritative: global ₹2,000; STT ₹700; TTS ₹800; job parsing ₹300; dispute summaries ₹200. There is no per-account rupee budget. Actual authorised provider expenditure is ₹0 during this batch.

## D-19-J — STT price lifecycle, review and stale-price policy (owner-approved, 2026-12-29)

- The approved STT rate is ₹0.49 per minute, pay-as-you-go, billed per second, from the official Sarvam pricing page. Verified-on date and source URL are recorded on each version. No expiry is invented: the provider has not published one. No 2027 replacement pricing is invented.
- Conservative internal rounding: `ceil(billed_seconds × 490000 / 60)` micro-INR. This is a MoKama policy. It is not a provider billing rule.
- The LLM introductory expiry (`2027-01-01T00:00:00+05:30`, exclusive) is preserved independently and does not apply to speech.
- **Staleness:** a price becomes stale at 00:00 IST on the 90th calendar day after `verified_on`. An earlier explicit expiry wins. A known provider pricing change requires immediate review and suspends new admissions for that price.
- **No automation:** there is no automatic renewal, no fallback price, no introductory extension, and no runtime price versions. Reverification is an authorized, audited operator action. It must keep the same rates. A changed rate requires a replacement.
- **Historical identity:** attempts, reservations and accounting keep the price version they were admitted under. Staleness does not erase obligations and does not block reconciliation.
- **Provisioning and lifecycle:** the only write path is `app/modules/ai/price_provisioning.py`, run through `scripts/provision_ai_price.py` (actions `provision`, `reverify`, `replace`, `suspend`). It requires the owner database URL, an interactive terminal and a typed `PROVISION`. It is dry-run by default. A `verified_on` later than the current IST date is refused. Closing a version appends a closure row. Each action writes an append-only audit record.
- **Runtime:** `mokama_app` has SELECT only on `ai_price_versions` and `ai_price_closures`. No request path creates, closes or suspends a price.
- **Shared scope:** the policy applies to all AI pricing infrastructure, not only STT.

## D-19-K — Speech language mismatch returns a reviewable transcript (owner decision, 2026-12-29)

- For a structurally valid, nonempty transcript from the authenticated employer's own request, the requested language is preserved. The detected language is preserved when supplied.
- A documented null detected language is not malformed. `language_probability` is not required. MoKama never fabricates language confidence or translations.
- A detected language that differs from the requested one returns `review_required: true` with `review_reason: language_mismatch`. A null detected language returns `review_reason: language_undetermined`.
- The transcript is never submitted automatically for job parsing. Downstream use requires explicit user confirmation or correction (19C-3). No job is created or published automatically, and STT is never resubmitted because of a mismatch.
- Expenditure is settled before this decision and is independent of whether the user accepts the transcript.
- Malformed metadata, malformed responses, and genuinely invalid transcripts still fail closed.
- Synthetic Odia, Hindi, English and mixed-language fixtures test the logic only. No native-speaker quality is claimed.

## D-19-L — Runtime privileges on AI accounting are column-scoped (unmerged 0013 correction, 2026-12-29)

- Discovery: `mokama_app` had table-wide UPDATE on `ai_attempts`, `ai_reservations` and `ai_budget_counters`. Protection relied only on CHECK constraints.
- Correction in unmerged migration 0013 (not on `main`): UPDATE is granted per column only. Reservations: state, updated_at, decided_at, release_reason, actual_micro_inr, authoritative_micro_inr. Attempts: state, finished_at. Counters: committed, reserved, unknown and overrun micro-INR, plus updated_at. Budget limits, price bindings, reserved amounts on reservations, request fingerprints and linkage are read-only to the runtime role.
- Price versions: SELECT only. Accounting history remains protected by the existing triggers and CHECK constraints.

## D-19-M — Batch 19C-2 owner decisions: notification TTS, private audio cache, consent and price (owner-approved, 2026-12-29)

Owner decisions recorded verbatim in substance. Implementation status is tracked in `docs/PROMPT_19_IMPLEMENTATION_STATUS.md`, not here.

1. **Text sources.** Batch 19C-2 speaks only the user's own authorized notifications, using the existing reviewed English, Hindi and Odia notification catalogue (`en`, `hi`, `or`). Text is resolved server-side. There is no arbitrary text-to-speech proxy, no unreviewed Odia translation and no automatic LLM translation. The source-resolution design must allow further approved source types without rewriting the TTS engine.
2. **Job-summary TTS is a mandatory tracked follow-up, not a permanent exclusion.** A separate proposed template covers English, Hindi and Odia with approved public fields only: job title, trade, district, wage and wage basis, start date, working hours, number of workers required. It excludes private contact details, precise locations, internal notes and restricted information. Job-summary TTS stays inactive until the owner approves the templates and a native speaker reviews the Odia copy.
3. **Private audio retention.** Maximum 30 calendar days from successful generation, with an explicit immutable `expires_at`. Cache hits never extend retention. Audio is inaccessible immediately at or after expiry. Access is denied immediately on withdrawal of applicable AI or voice consent, deletion or inaccessibility of the source notification, revocation of user authorization, account deletion (erasure required), or a change in source content or material synthesis policy. Invalidated audio is physically deleted. Temporary suspension denies access per the approved authorization policy.
4. **Storage deletion.** A minimal extension to the storage abstraction supports safe, idempotent deletion. Key validation, ownership checks, path-traversal and symlink protection are preserved. A missing object is an idempotent success. Original evidence and unrelated files are never deleted. No new dependency without approval.
5. **Cleanup sweep.** A durable scheduled mechanism on the existing scheduler infrastructure, owner-specified to run hourly, in bounded resumable batches, with duplicate-processing prevention, transient-failure retry, durable deletion state until confirmed, surfacing of persistent failures, orphaned-object recovery, and a target of physical deletion within 24 hours of expiry or invalidation. Authorization and expiry checks work independently of sweep execution.
6. **Financial and audit integrity.** Cache deletion never deletes or alters AI financial accounting, provider attempts, budget reservations, reconciliation records or required audit history. Only authorized minimal metadata is retained. Raw audio never appears in audit records or logs.
7. **Consent.** TTS requires both `ai_processing` and `voice_processing`, both active and on the approved version. Consent is enforced before synthesis, on every cache hit, immediately before provider submission, and before audio delivery. Withdrawal of either purpose blocks access immediately and triggers deletion of cached audio. Missing consent returns 403 `AI_CONSENT_REQUIRED`; an outdated version returns 409 `AI_CONSENT_VERSION_OUTDATED`. A consent refusal makes no provider submission and no expenditure. `ai_evaluation_retention` stays optional and independent. Consent notices must explicitly cover text-to-speech, external provider processing and private audio caching. Production notice copy is not approved in this batch (see the consent module's `APPROVED_NOTICES`), so production consent stays fail-closed until that copy is approved.
8. **Price.** Sarvam Bulbul v3 at ₹3.00 per 1,000 characters, pay-as-you-go, from the official pricing page `https://docs.sarvam.ai/api/getting-started/pricing.md` (verified 2026-12-29; no introductory expiry). Exact integer accounting at 3,000 micro-INR per billable character. The ₹800 monthly TTS allocation is preserved. The D-19-J 90-day verification policy applies. Provisioning is through the authorized operator script in development and test only. No production provisioning or activation, no automatic renewal, no runtime price creation, no live provider call and no real expenditure.

Owner closure decisions (approved 2026-12-29, Batch 19C-2 closure). These resolve the three implementation choices that were previously labelled as awaiting confirmation, and the verification clauses of the retention answer:

- **A. Per-recipient private cache isolation.** Cache objects and index entries are scoped to one authorised recipient, keyed by a keyed HMAC of recipient, source identity, text and voice parameters. No cross-account sharing, even for identical text.
- **B. Retention anchored to generation.** Maximum 30 days from successful generation, recorded durably as `generated_at`. `expires_at` is set once at activation to exactly `generated_at + 30 days` and is immutable afterwards. Request admission does not start the clock. A pending generation and a failed publication have separate bounded recovery and cleanup. A cache hit never extends retention. Audio is inaccessible at exactly `expires_at`. (Supersedes the admission-anchored expiry in the 0014 window; implemented by migration `0015_ai_tts_generation_anchor`.)
- **C. Hourly cleanup sweep.** `TTS_CACHE_SWEEP` is approved under SELF_MANAGED scheduling, with one durable identity per hourly occurrence. Processing is bounded; ownership is fenced by a lease; transient failures retry with backoff; deletion is idempotent; no external storage operation runs inside a database transaction; expiry and authorisation are enforced at read time, independent of the sweep; physical deletion targets 24 hours after expiry or invalidation; persistent deletion failures are observable.
- **D. Serving a valid cached entry during provider unavailability.** An existing valid private entry may be served during provider unavailability, an open breaker, or an expired synthesis price, only when TTS is enabled, authentication is valid, both consent purposes are valid, resource authorisation passes, the notification is eligible, the audio is unexpired and valid, the request quota passes, and no provider submission or financial reservation occurs. An explicitly disabled TTS feature rejects every request, including cache hits.
- **E. Local runtime storage.** `.local/` is ignored by Git for local runtime storage. Generated audio and private storage objects are never committed. Automated tests use isolated temporary storage.

Withdrawal refusals are part of this decision. A request refused because consent was withdrawn before cache delivery releases its own quota charge through the token-owned refund, consumes no quota, returns no audio, makes no provider request and creates no financial reservation. A refusal after a potentially billable provider submission is not evidence of zero expenditure.

## Batch 19C-3 — voice-assisted employer job drafting (decisions, 2026-12-29)

Owner authorisation (Batch 19C-3 implementation continuation) resolved the open implementation
choices below. Each decision states what it does and what it does not do.

- **D-19-N. Supersession of the four-field job draft.** The four-field `JobDraft` (`trade`, `city`,
  `headcount`, `hourly_rate_paise`) and its provider schema are superseded by the Part I I3
  extraction schema (`job_parse_v2`), plus the approved `end_time` and `wage_scope` fields. There
  is one extraction engine: `voice_draft.Extraction` and `voice_draft.build_draft`. The behavioural
  assertions of the earlier tests are preserved: strict rejection of extra keys, wrong types,
  booleans as numbers, string money, and out-of-range values. Fixtures were updated to the new
  shape. No test was deleted or weakened. The deterministic 27-test suite keeps its assertions.
- **D-19-O. Four object classes are never interchangeable.** Untrusted provider extraction, validated
  suggestion, authoritative catalogue match, and employer-confirmed `JobCreate` input are distinct
  types. The provider never constructs a `JobCreate`. Only the explicit `POST /jobs` submission
  creates a job.
- **D-19-P. Multiple workers.** One worker per job is preserved (Part M1). A stated quantity above
  one is kept as `requested_worker_count`, returns `one_worker_per_job`, and requires employer
  resolution before the draft counts as complete. The system never creates several jobs, never
  multiplies or divides a wage, and never changes booking cardinality. "Per worker" keeps the
  amount per worker. A "group total" is never divided: the wage is left unset and reported missing.
  An unstated scope requires clarification.
- **D-19-Q. Authoritative reference resolution.** Only the backend establishes trade and geography
  IDs, from the active catalogue. Matching is exact after normalisation. English names and trade
  slugs always match. Hindi and Odia names match only when reviewed in the catalogue. No approved
  alias table exists, so aliases are not matched (tracked blocker). The district→state and
  block→district hierarchy is enforced, and conflicts are reported as `contradictory`. Inactive rows
  are never selectable. The pilot area is never widened. A precise address is never derived.
- **D-19-R. Voice origin is a consent selector, not a proof.** `source: voice_transcript` adds the
  VOICE_PROCESSING check at pre-check, admission and attempt. It carries no STT operation
  identifier: the STT stage stores nothing that could prove ownership. A client claim is never
  trusted for authorisation beyond selecting which consent to check.
- **D-19-S. Independent stages and re-authorisation.** STT and job parsing are separate operations.
  Each stage re-checks the active employer role, the session, and the consent version. A successful
  STT is never standing permission for another provider call. AI_EVALUATION_RETENTION stays optional
  and independent.
- **D-19-T. Wage ceiling fails closed before spend.** `WAGE_SANITY_MAX_PAISE_PER_DAY` is read before
  quota, reservation or provider call. A missing or invalid setting returns `AI_UNAVAILABLE`.
- **D-19-U. Reference date per logical parse.** The IST reference date is sent in the user message
  and fixed for the whole logical parse. It is not read again on retry.
- **D-19-V. Employer selections are never defaulted.** `funding_plan` and the worker-count resolution
  are always employer selections. The AI never chooses a payment mode, funding plan, commission or
  provider.
- **D-19-W. Introductory price boundary.** The approved exclusive boundary is
  `2027-01-01T00:00:00+05:30`. Nothing extends it and no 2027 rate is invented. The boundary has
  passed per the owner's report. The sandbox clock reads 2027-01-02 UTC, while this session's stated
  date is 2026-12-29. That discrepancy is recorded for the owner and is not resolved here. The
  pricing code reads the injected clock and fails closed once the price is expired. No production
  activation is authorised.
- **D-19-Y. Missing wage basis is a missing field.** A draft with neither a per-day nor a per-hour
  wage, and no job type, lists `wage` as missing. Nothing is inferred and the draft stays
  `review_required`. Synthetic successor prices are test-only, carry an explicit verification date,
  and are refused once older than 90 days (`PRICE_MAX_VERIFICATION_AGE_DAYS`).
- **D-19-X. Language dataset and native review.** Offline synthetic fixtures, deterministic contract
  assertions, mocked provider output, native-reviewed examples and live-provider evaluation are
  separate evidence classes. Mocked output never proves language accuracy. Native Odia review and
  pilot cases remain owner prerequisites.
