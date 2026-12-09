# Session handover

## Current task — Prompt 05 profiles and verification (2026-12-09)

Prompt 04 PR #6 is **MERGED**. Assigned branch `arena/151c9652-mokama-v1`
from `main` at `c725d2e0f80886b5bfc9415d40e45f060661020a`.
Baseline `make ci-tests` passed 631 tests, zero skips, 88.49% coverage.
Prompt 05 code, migration `0007_profiles_verification`, real PostgreSQL/Redis
and synthetic private-storage tests passed the chained local `make ci-tests`: 255
integration + 400 unit = 655 full suite, zero skips, 86.13% coverage. Do not
merge this PR as agent and do not begin Prompt 06. Detailed storage, legal-notice, eligibility, recovery and
production dependencies: `docs/PROFILE_FILE_VERIFICATION.md`. This project
still lacks real verified Odisha geography, production legal text, an approved
scanner and provider integrations. PR #7: https://github.com/AJBiswojit/mokama-v1/pull/7.
Both push workflow `48303531669` and PR workflow `48303552418` passed all four
jobs (Python 3.11, Python 3.12, dependency audit, workflow syntax) at code/docs
head `1c1990bcb8fd2a5d21b6aea7036a0c365233e5b2`. This later documentation
record also requires an exact-head CI check after push.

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

### Remaining gates and dependencies

The chained local gates passed on the code/docs head; verify the final
documentation commit in GitHub CI after push. Strict mypy, Ruff, docs, Docker syntax, lock check, workflow-equivalent
runtime dependency audit and Alembic drift passed locally. Do not activate production notices, scanned uploads or
identity recovery decisions without the approvals documented in
`docs/PROFILE_FILE_VERIFICATION.md`. Prompt 03 geography still requires a
verified LGD manifest and import; no synthetic location is launch data.

## Prompt 02 — schema, migrations and CI investigation (historical, MERGED)
