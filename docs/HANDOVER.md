# Session handover

## Current task — Prompt 04 authentication (2026-12-08)

**Updated continuation:** Stage A commit `703ef33ba742d7b77c854c8961bc8b55f6e3e577` is pushed and both push/PR CI runs passed. Local Stage B includes OTP/Turnstile, registration/consent, PIN lock/recovery, refresh replay, ownership and pending-only lost-phone recovery. Full local gates: 246 integration + 384 unit = 630 passed, zero skipped, 88.48% coverage; Ruff, strict mypy, docs, Docker config, lockfile, Alembic drift and pip-audit passed. Stage B remains uncommitted pending exact-head CI. Do not merge or begin Prompt 05. Production SMS/CAPTCHA and lost-phone review/notice operation are not verified. `docs/PROGRESS.md` is the current ledger.

Branch `arena/5bab5d10-mokama-v1`, based on `main` at
`23740c5cc3af8e28fd906ca7a71b8382368ab50d`. Prompt 03 PR #5 is **MERGED**.
Prompt 04 PR #6 is open and must not be merged yet. The initial PR head was
`2f81e391172c0c2766a807aa7fd4a7053799eb34`; push and PR runs `48132277451` and
`48132300359` failed strict mypy (app+scripts+tests). Commit `1d8f782` fixes the
three test-double typing errors. On head `1d8f7829faa875c967d8032ea1772b11e25cdd27`,
push run `48136082362` and PR run `48136089215` pass lint/types/docs/Docker/lock
and dependency/workflow jobs but fail integration at
`test_restricted_runtime_auth_and_refresh_replay_revoke_family`; sanitized logs
withhold the exception and artifact/log retrieval returned EOF. Local `make
ci-tests` passes. The audit found significant feature and security evidence gaps;
merge is blocked. Do not begin Prompt 05 or merge PR #6.

Before implementation the Prompt 03 baseline was reproduced: 609 passed,
zero skipped, 93.04% coverage (234 integration, 375 unit). Latest local
`make ci-tests`: 626 passed, zero skipped (244 integration, 382 unit), 87.45%
overall coverage; auth-module combined coverage is approximately 60% (otp 72%,
recovery 14%, router 67%, service 43%, tokens 84%). These local results do not
replace CI; on the recorded head, all CI matrix jobs failed at mypy before tests.
The full audit remains open; current gaps are recorded below.

The authentication implementation reuses existing identity models, Base, UoW,
Redis, settings service, security primitives and rate limiter. Migration
`0006_auth_sessions` adds auth method and recovery cooldown fields.
The only defined PIN shape is six numeric digits, recorded as a conservative
assumption because Prompt 04 omitted a PIN format/length. No mock delivery is
used in production; Arena has no real SMS adapter credentials/connectivity.

### What Prompt 03 delivers

- Migration `0005_reference_data_contract` (head; extends 0004). Translations are
  nullable with a review status; LGD and Census codes are namespaced; `is_active`
  and `sort_order` on the geography tables; the runtime role is read-only for
  reference data and settings. Downgrade refuses rather than discarding data.
- Settings: one typed registry (`app/modules/reference/settings_registry.py`),
  a service with a 60 s monotonic TTL, Redis invalidation on
  `mokama:settings:invalidate` (publish after commit only), and coalesced refresh.
- Seed: `make seed` (`scripts/seed_reference.py`). Idempotent. Operator values and
  reviewed translations survive reseeding.
- Geography importer: `make import-locations` (`scripts/import_locations.py`).
  Validates the full dataset first. Synthetic data is refused unless
  `--allow-synthetic`, and that flag is refused in prod. See `docs/DATA_IMPORT.md`.
- Six public endpoints under `/api/v1/ref`, with ETag, 304, `Vary` and a strict
  `/ref/config` allowlist.

### CI status

- First run on `1f19bce` (run 48103296077) failed 10 migration tests on py3.11 and
  py3.12. Confirmed defect: the fresh-database fixtures ran `CREATE DATABASE`, which
  needs CREATEDB. Reproduced locally under a non-CREATEDB role. The fix (`a8450ff`)
  resets the owned `mokama_migrations_test` in place. The historical CI cause is not
  confirmed: the CI service role was a superuser, and CI logs are not retrievable from
  the sandbox. See `docs/PROGRESS.md`, "Prompt 03 — evidence".
- Under the restricted role on the current tree: 35 passed, 1 failed. The failure is
  `test_runtime_database_role_is_real_restricted_and_non_owner`, which needs CREATEROLE
  (a Prompt 02 test). Known limitation.
- Final head: see the PR. CI on the exact head is the required gate.
- Redis 7 (the CI version) and Python 3.12 have not been run locally. Local runs use
  Redis 6.2.14 and Python 3.11.2.

### Known gaps

- Odia names are NULL on all 15 seeded trades and all 10 seeded employer categories.
  Hindi names are NULL on all 10 employer categories. Until these are supplied, a
  downgrade to 0004 is refused by design.
- `PROVIDER_MAX_HOLD_DAYS` must reject NULL before ESCROW is enabled. Not enforced
  yet. Prompts 13 and 14.
- `HOLD_BUFFER_DAYS` = 5 is flagged unverified.
- Two `PaymentMode` enums remain (D-03-15).

### Production geography is INCOMPLETE

No verified LGD export is in the repository, and the sandbox cannot download one
(the portal is CAPTCHA-gated; the sandbox allows only GitHub, npm and PyPI). No
district, block or code has been invented. The next session or operator must
supply a verified export and run `make import-locations` with a manifest. Until
then, any feature that needs real Odisha districts or blocks is blocked.

### Next steps for the next session

1. Complete the Prompt 04 audit and resolve the documented CI/type and
   implementation gaps on PR #6; rerun all required gates and verify exact-head CI.
2. Keep PR #6 open and unmerged pending owner review. Do not start Prompt 05.
3. Prompt 03 production geography remains incomplete; the next applicable
   geography work still requires a verified LGD export and manifest.

## Prompt 02 — schema, migrations and CI investigation (historical, MERGED)
