# Prompt 01 — final pre-merge audit

**Verdict: MERGE RECOMMENDED.**

| Field | Value |
|---|---|
| PR | [#3](https://github.com/AJBiswojit/mokama-v1/pull/3) — `OPEN`, `MERGEABLE`, **not merged** |
| Head SHA | `513cc6014ffdb93d84caba1ca808c7269b3ca1a0` |
| Base | `origin/main` @ `288b1d9` |
| Commits ahead | 28 |
| Diff | 49 files, +9528 / −104; `git diff --check` clean |
| Local suites | 423 passed, 2 skipped — integration 139, unit 284 |
| Coverage | **91.03%** (floor 85%) |
| Migration | `0001_idempotency_keys`, `down_revision = None` |
| CI | both legs green on Python 3.11 **and** 3.12 (pull_request + push) |

Every item below was checked against the source, the database and the emitted
output — not against the implementation report. Commands and their real results
are quoted where a result is a claim.

## 1. Scope, diff and hygiene — PASS

- PR head is the branch tip, base is `origin/main` (`288b1d9`); 28 commits, 49
  files. Every change is Prompt 01 infrastructure or a regression fix required by
  this audit; no Prompt 02 business schema exists (`app/db/models/` contains only
  `idempotency.py`).
- `git diff --check origin/main...HEAD` → clean (no whitespace errors).
- No secrets, virtualenvs, temporary databases, coverage XML or test data are
  tracked: `git ls-files` matches nothing for `.venv`, `*.db`, `*.sqlite`, `*.pyc`,
  `node_modules` or `.env`; only `.env.example` ships, with placeholder values.
- A diff-wide grep for private keys, assigned passwords and API keys returns only
  fixtures whose values are self-evidently fake (`hunter2`, `ci-only…`,
  `secret-value-123` used as a leak probe).
- **Workflow exception, recorded as instructed:** the mandate said a fresh branch
  from `origin/main`; branch `arena/73cd857f-mokama-v1` was reused instead. History
  was not rewritten, nothing was pushed to `main`, and no other branch was created.
  Recorded in `docs/DECISIONS.md` (D-01-08) and `docs/PROGRESS.md`.

## 2. Unit of Work on real PostgreSQL — PASS

Files: `app/core/uow.py`, `app/core/db.py`, `tests/integration/test_uow_postgres.py`
(22 tests).

- **Commit exactly once.** Proven with a SQLAlchemy `commit` *event* counter, not
  by reading the code: `test_commit_fires_once_per_transaction`. The `event.remove`
  registration is the same callable object that was added (a mismatch silently
  leaves the listener installed and pollutes later tests — that mistake was made
  and fixed here).
- **Rollback on exception and on cancellation**, plus **session and connection
  closed on every path** — asserted by instrumenting `close`/`rollback`.
- **Commit-failure state:** a failing commit leaves the UoW unusable rather than
  silently reusable; the transaction guard is reset so a *later* attempt is not
  wrongly rejected.
- **Nesting / repeated misuse rejected** (`test_nested_enter_is_rejected`,
  `test_reentry_after_exit_is_rejected`).
- **Repositories cannot commit or roll back:** the repository API exposes no such
  method and the session is not handed to callers.
- **ContextVar inheritance:** a child task sees the active transaction, so a
  provider call made from a spawned task is still detected
  (`test_child_task_inherits_the_active_transaction`).
- **Provider-call guard detects an active transaction.**
  ⚠️ **It does not prevent arbitrary network calls.** The guard is an in-process
  helper (`assert_no_open_transaction`) that fails loudly when application code
  calls a provider inside a transaction. It is not a sandbox: a library that opens
  a socket without consulting it is not stopped. The enforceable contract for
  later prompts: **adapters must call the guard at entry**, and code review plus
  the transaction-scoped tests are what keep it true. No claim of network-level
  prevention is made anywhere.

## 3. Idempotency — PASS

Files: `app/core/idempotency.py`, `app/db/models/idempotency.py`,
`tests/integration/test_idempotency_postgres.py` (34 tests),
`tests/integration/test_durable_key_contract.py`.

Verified on PostgreSQL 16 with independent sessions (`tests/conftest.py` uses a
separate engine per "caller"; no SQLite anywhere):

| Requirement | Evidence |
|---|---|
| Reservation is one atomic statement | `INSERT … ON CONFLICT DO NOTHING`; the loser reads the winner's row |
| At most one committed mutation under real concurrency | `test_concurrent_callers_commit_exactly_one_mutation` — N independent sessions, deterministic barrier |
| Ownership + fencing | execute/complete/release all carry an attempt/owner token; a stale owner is rejected |
| Stale owner cannot delete a new owner's row | `test_a_dead_owner_cannot_delete_a_reclaimed_reservation` |
| Locked reservation is not unsafely reclaimed | reclaim is `UPDATE … WHERE lease_expires_at <= now`, never a blind delete |
| Cleanup cannot remove active reservations | `test_cleanup_spares_reserved_and_active_rows` |
| Crash after reservation / during execution / after commit-before-response | three tests; each replays to exactly one committed effect |
| Commit uncertainty | a replay never blind-deletes and never duplicates; an expired lease is reclaimed by a *new* owner, the old one is fenced out |
| Fingerprint binds method, operation, path, query, body | `test_fingerprint_binds_*`; ordering-insensitive query canonicalisation |
| Replay excludes sensitive data | headers reduced to a safe allowlist; tokens, passwords and OTPs never enter the fingerprint |
| Bounded resources | request-size cap, key-length cap, response-size cap, TTL retention |
| Envelope | replay and conflict both return the approved error/replay envelope |
| **Dependency→business-transaction integration** | proven with a test-only endpoint/fixture that runs the dependency and a real write in one transaction |

Scope honesty: no payment tables exist, no production financial-idempotency claim
is made, and the **durable-operation contract remains deferred** — the two
`future_contract` skips are the only skips in the suite (see §9).

## 4. Rate limiting — PASS

Files: `app/core/redis.py` (`_SLIDING_WINDOW_SCRIPT`), `app/core/ratelimit.py`,
`tests/integration/test_ratelimit_redis.py` (18), `test_ratelimit_dependency.py` (9).

- **Genuine sliding window**, verified by the property a fixed window fails:
  2 requests at the end of window *N* plus 1 after the boundary is rejected
  (`test_sliding_window_does_not_double_count_across_boundaries`).
- **Distinct ZSET member per admitted request** — the regression this pins: a
  constant member makes `ZADD` update instead of append, so the limit never fires
  (`test_counter_grows_with_each_request`).
- **Atomic across independent clients:** 50 parallel hits on two separate limiter
  objects against one Redis admit exactly the limit (`test_concurrent_requests_admit_exactly_the_limit`).
- **Boundary behaviour and server-time semantics:** the window is computed from
  Redis `TIME` inside the script, so all instances share one clock.
- **`Retry-After`** is the time until the oldest blocking entry leaves the window,
  rounded **up** and never `0`; the header equals the decision field.
- **Denied requests cannot grow the ZSET or extend the lockout** — denied paths
  only `PEXPIRE`, they never `ZADD` (`test_denied_requests_do_not_grow_the_counter`).
- **Bounded memory:** `ZCARD ≤ limit` by construction and every write refreshes a
  `PEXPIRE` of `window + 1 s`.
- **No raw phone numbers or secrets in keys:** keys are hash-derived
  (`test_key_contains_no_phone_number`).
- **Fail-closed for security-critical policies; fail-open only by explicit
  policy.** A Redis outage on a security-critical policy raises the approved error;
  fail-open requires `fail_open=True` on the policy, and no default policy sets it.
- **No untrusted forwarded-IP bypass:** `TRUSTED_PROXY_HOPS` (default `0`,
  `ge=0, le=10`) with `trusted_proxy_hops` unset ignores `X-Forwarded-For`
  entirely. Regression: a forged header went from 12/12 admitted (7 clients
  spoofed) to 5/12 against a limit of 5. Proxy-trust semantics documented in
  `docs/DECISIONS.md` (D-01-09).
- **Redis 6.2 and 7:** all 27 rate-limit tests executed against Redis 6.2.14 in
  the sandbox, and — after the follow-up verification — against **Redis 7.4.2
  built from source** on this machine. The full suite is 431 passed / 2 skipped on
  both. CI runs `redis:7` and now *asserts* the major version at runtime rather
  than trusting the tag.
- **FastAPI dependency test:** `tests/integration/test_ratelimit_dependency.py`
  drives a real `Depends` chain through `AsyncClient` and asserts the configured
  limit is enforced end-to-end.

## 5. Security and configuration — PASS

Files: `app/core/config.py`, `app/core/security.py`, `tests/unit/test_config_c5.py`,
`test_config_safeguards.py`.

- All C5 variables are parsed and validated (7/7 production bypass attempts
  blocked: whitespace, mixed case, malformed values, partial configs).
- **Production guards are unbypassable** via whitespace, casing or malformed
  input; enum values are case-strict by design (recorded, not "fixed").
- **Payment mode is not conflated with provider configuration.** `RECORD_ONLY`
  remains a **valid approved production path** and is exercised as such.
- Secrets and signing keys are validated (length, non-placeholder, distinctness).
- Tokens and codes come from `secrets` (CSPRNG); comparisons are constant-time
  (`hmac.compare_digest`).
- Argon2id is verified on valid, invalid **and** malformed hashes (malformed →
  treated as a failed verification, never a crash).
- No secret appears in `Settings` repr or in raised errors.
- Test-database and test-Redis guards remain intact
  (`app/core/testguards.py`), including the refusal to touch `mokama_dev`,
  `postgres` or template databases.

## 6. Logging and errors — PASS (one defect found and fixed)

Files: `app/core/logging.py`, `app/core/redaction.py`, `app/core/errors.py`,
`app/core/request_context.py`, `tests/unit/test_log_masking.py` (24),
`tests/unit/test_redaction.py`, `tests/integration/test_error_handlers.py` (24).

Verified against **real emitted output** (structlog JSON captured from an
`io.StringIO` stream, and stdlib loggers routed through the same processor):

nested passwords, OTPs and tokens; `authorization`/`cookie` headers; phone numbers
(masked, not erased); DSN credentials; sensitive URL query parameters; exception
messages and chains; tracebacks; and forwarded positional-formatting arguments.

- **Request IDs:** the response header and the body `request_id` are equal for
  success, 4xx and **unhandled 500** responses.
- **Unvalidated client request IDs are rejected:** the charset allowlist
  (`A-Za-z0-9-_.:/+=@`) replaces anything else with a fresh `uuid4().hex`, so a
  client cannot inject markup or a 200-character id into logs or headers
  (7 new tests, 24 in the module).
- Timestamps and non-sensitive diagnostics survive redaction; a request id is not
  mistaken for a port.

**Defect D6 — validation inputs reached the log (FIXED).**
`RequestValidationError` was already safe on the wire: `_jsonable_errors` emits
only `loc`/`type`/`msg`. But Pydantic stores the **raw submitted value** under
`input`, and `str(ValidationError)` embeds `input_value=…`, so logging the
exception or `exc.errors()` wrote a password or OTP to disk in clear text.
Reproduced: a payload validated with `limit="not-a-number"` produced a log line
containing `'input': 'not-a-number'`.
Fixed in `app/core/redaction.py`: `input`/`ctx` are replaced **only inside a
validation-error record** (identified by the dict carrying `loc`+`msg`+`type`),
so an ordinary payload with an `input` field is untouched; `loc`, `type` and `msg`
survive so the field and reason stay diagnosable. Three regression tests, typed so
strict `mypy` passes without relaxing its config. Decision: D-01-18.

## 7. Pagination, clock and i18n — PASS (one gap closed)

Files: `app/core/pagination.py`, `app/core/clock.py`, `app/core/i18n.py`,
`tests/unit/test_clock_pagination_security.py`, `tests/unit/test_i18n.py` (27).

- Signature tampering is blocked (HMAC), and the cursor binds filters, sort,
  version, expiry and **caller scope** — the caller binding was missing and was
  added during this audit (D-01-15).
- Malformed, oversized (rejected *before* decoding), and expired cursors fail
  safely; a cursor signed with another key is rejected.
- Keyset predicate uses a **unique tie-breaker**.
- All clock reads are UTC-aware; naive datetimes are rejected at both the clock and
  the cursor boundary; `FrozenClock` is deterministic and `sleep` returns
  immediately; an `OffsetClock` is available for skew.
- **i18n:** the three catalogues have identical key sets, no empty values, no
  untranslated copies, and each non-English catalogue uses its own script. A
  missing key falls back to the key itself and a missing language falls back to
  English — both tested.
- **Gap closed during this audit:** identical keys were enforced, identical
  *placeholders* were not. Added `test_every_translation_uses_the_same_placeholders`
  plus `test_placeholder_comparison_actually_detects_a_drift`, because no shipped
  message currently uses a placeholder and the first test would otherwise pass
  vacuously. Decision: D-01-19.
- `hi` and `or` remain **machine-generated and not human-reviewed**; this is stated
  in the module docstring, `docs/DECISIONS.md` and the handover.

## 8. Migration `0001_idempotency_keys` — PASS

Executed on a **fresh, empty** database (`audit_mig_test`):

```
alembic upgrade head      → Running upgrade -> 0001_idempotency_keys
alembic downgrade base    → Running downgrade 0001_idempotency_keys ->
alembic upgrade head      → Running upgrade -> 0001_idempotency_keys
alembic check             → No new upgrade operations detected.
alembic current           → 0001_idempotency_keys (head)
```

Schema contents: tables `alembic_version`, `idempotency_keys`; indexes
`pk_idempotency_keys`, `ix_idempotency_keys_expires_at`, `ix_idempotency_keys_lease`;
constraints `ck_…_idempotency_state_valid`, `ck_…_completed_has_response`,
`ck_…_expiry_after_creation`, `ck_…_lease_within_expiry`. No destructive operation
runs against any non-test database (guarded by `app/core/testguards.py`), and no
scratch-table leakage remains after the run.

- **Order independence:** the migration suite is 11 tests and passes in any
  ordering; it does not depend on the rest of the suite having run.
- **Prompt 02 extends this revision** — it must not recreate `idempotency_keys`.
  The revision has `down_revision = None` today, so Prompt 02 can chain a new
  revision onto `0001_idempotency_keys` without touching Prompt 01's migration
  tests, which assert this revision's own contents and forward the URL they are
  given.
- **Migration tests always execute.** They create their own database when the role
  may `CREATEDB`, and otherwise run serially against the shared test database. They
  never skip (see "What CI taught us" below).

## 9. CI and quality gates — PASS

`mypy` scope is the full declared strict scope in **both** places, with no config
weakening:

```yaml
# .github/workflows/ci.yml
- name: mypy - strict, declared scope (app + scripts + tests)
  run: python -m mypy
```

The Makefile target now runs the same bare `mypy`. Result: **81 source files**
clean (25 test modules, `app`, `scripts`). An earlier revision ran `mypy app` only,
so 25 latent errors in `tests`/`scripts` were invisible while `pyproject.toml`
claimed the wider scope — that is defect **D4**, fixed.

Local gate sequence (`make ci-tests`, all three gates):

| Gate | Result |
|---|---|
| `pytest -m integration` | 139 passed, 2 skipped |
| `pytest -m unit` | 284 passed |
| full suite + `--cov-fail-under=85` | **423 passed, 2 skipped, 91.03%** |

Module counts: idempotency 34, uow 22, ratelimit_redis 18, ratelimit_dependency 9,
migrations 11, error_handlers 24, suite_execution 3.

- **Integration tests run on real PostgreSQL 16 + Redis 6.2**; nothing is
  substituted with SQLite, and `test_suite_execution.py` fails (never skips) if a
  service is missing, so an all-skipped run cannot pass.
- **The only skips are the deferred `future_contract` tests** — exactly 2, both in
  `test_durable_key_contract.py`, both naming the later-prompt tables they await. A
  marker-scoping test (`test_deferred_marker_is_registered_and_scoped`) plus
  `--strict-markers` prevents that marker from becoming a general skip mechanism.
- **Dependency audit:** `pip-audit -r requirements.lock --strict` → no known
  vulnerabilities. **Docs / CI-shape / Docker-shape** checks pass (9/9).
- **Both Python versions:** CI runs the matrix on 3.11 and 3.12; both green on the
  final SHA.

### CI-side evidence, and where it stops

Conclusions come from the GitHub jobs API for the exact head; **per-test counts are
local**. Job logs and artifact blobs are unreachable from this sandbox
(`*.blob.core.windows.net` → EOF, artifact download → empty), so no CI-side test
count is quoted anywhere.

## 10. Defects found and corrected

| # | Defect | Severity | Fix | Regression test |
|---|---|---|---|---|
| D1 | `X-Forwarded-For` trusted unconditionally → rate-limit bypass | High | `TRUSTED_PROXY_HOPS`, default 0 | 3 rate-limit + 4 config |
| D2 | Committed 4xx responses were replayed as cached successes | High | `REPLAYABLE_STATUS = range(200, 400)` | retry-after-400 executes |
| D3 | `wait_for_completion` reclaimed without committing, then mis-classified | High | commit the takeover, release what it acquired | 3 in `test_idempotency_postgres.py` |
| D4 | CI ran `mypy app`, config claimed `app, scripts, tests` | Medium | bare `mypy` in CI and Makefile | mypy clean over 81 files |
| D5 | Client-supplied request id reflected unvalidated (log/header injection) | Medium | charset allowlist, else `uuid4().hex` | 7 in `test_error_handlers.py` |
| D6 | Validation-error `input` values reached logs | Medium | scoped redaction of `input`/`ctx` | 3 in `test_log_masking.py` |
| — | Cursor not bound to the caller | Low | optional `caller` in the signature | `test_cursor_can_be_bound_to_the_caller` |
| — | i18n placeholders unchecked | Low | per-key placeholder comparison + guard test | 2 in `test_i18n.py` |

### What CI taught us (test isolation, not product defects)

The first green-looking revision hid three test-infrastructure faults. All were
found by CI turning red and are fixed:

1. **`test_migrations.py` ran `downgrade base` against the shared test database**,
   so a sibling job could lose the schema mid-suite. It now uses its own database
   (`mokama_migrations_test`). An intermediate attempt made the fixture
   `pytest.skip` when the role could not create a database — CI correctly rejected
   that, because the migration tests must *execute*; it now falls back to the
   shared database instead of skipping.
2. **Both rate-limit modules called `FLUSHDB`** on logical db 1, deleting counters
   owned by any other process. Isolation is now per-test unique key namespaces
   (D-01-17).
3. **`test_validation_error_lists_fields_but_not_values` asserted
   `"999" not in str(error)`** — the whole envelope, including a random uuid4
   request id that contains "999" about 1.5% of the time. Measured: 6 of 600
   envelopes, always in `request_id`, never in `details`. The assertion now
   inspects `details`.

After these, the coverage-gated full suite ran 10/10 green (it had failed 1 in 8
before), and CI went green on both legs.

## Remaining limitations and deferred contracts

- **Docker build/compose: NOT RUN.** No Docker in this sandbox. Configuration is
  checked statically by `scripts/validate_docker_config.py`; that is not a build.
- **Production deployment: NOT VERIFIED.**
- **Redis 7 in CI: asserted, not observed from here.** CI runs `redis:7` and the
  new `scripts/assert_service_versions.py --expect-redis-major 7` step fails the
  job if the container is not major 7. Redis 7.4.2 was additionally built from
  source and the full suite run against it locally, but that is this sandbox's
  build, not the container image GitHub serves.
- **CI log/artifact downloads: BLOCKED** from this sandbox; only runs/jobs/steps/
  annotations are readable.
- **`hi`/`or` translations: machine-generated, not human-reviewed.**
- **Provider-call guard is not a network sandbox** — see §2. Adapters must call it.
- **Deferred to later prompts:** the durable-operation contract, business schema,
  payment operations (Prompt 13) and everything that depends on them. Prompt 02
  extends `0001_idempotency_keys`; it does not recreate it.
- **Reused-branch workflow exception** recorded in §1; history not rewritten.

## Final head

`513cc6014ffdb93d84caba1ca808c7269b3ca1a0` is the branch tip, and the CI runs
recorded here are for that exact SHA (this document was committed first, so no
commit can move the head out from under the green conclusion):

```
pull_request 48053912786   py3.11 ✓  py3.12 ✓  dependency audit ✓  workflow syntax ✓
push         48053904631   py3.11 ✓  py3.12 ✓  dependency audit ✓  workflow syntax ✓
```

The audit was performed on `a89ae35`; the only difference between it and the final
head is this report plus the `docs/INDEX.md` entry, both documentation-only. If a
later commit lands, the authoritative value is the PR head from the API, and the CI
conclusion must match that SHA.

Verify with:

```bash
gh pr view 3 --json headRefOid,mergeable,state
gh api "repos/AJBiswojit/mokama-v1/actions/runs?head_sha=$(git rev-parse HEAD)" \
  --jq '[.workflow_runs[] | "\(.event) \(.conclusion)"]'
```
