# Session handover

## Current task — Prompt 04 authentication (2026-12-08)

Branch `arena/5bab5d10-mokama-v1`, based on verified `main` at
`23740c5cc3af8e28fd906ca7a71b8382368ab50d`. The reviewed Prompt 03 head
`6adadfb7882f32a6c8be750a5d6763793080e783` and merged tree hash were verified
against local HEAD; shallow clone explains the absent historical object. PR #5 is
**MERGED**. Prompt 04 implementation is approved; do not start Prompt 05.

Before implementation the full Prompt 03 baseline was reproduced: 609 passed,
zero skipped, 93.04% coverage (234 integration, 375 unit) on Python 3.11.2,
PostgreSQL 16.16 and Redis 6.2.14. Current implementation and final validation
status are recorded in the Prompt 04 section of `docs/PROGRESS.md` and this file.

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

1. Obtain a verified LGD export for Odisha (states, districts, blocks) and write
   its manifest. Run `make import-locations DRY_RUN=1` first, then the real run.
2. Confirm the `HOLD_BUFFER_DAYS` value (seeded as 5, flagged unverified).
3. Prompt 04 is the next prompt. It must not start before this PR is reviewed.

## Prompt 02 — schema, migrations and CI investigation (historical, MERGED)
