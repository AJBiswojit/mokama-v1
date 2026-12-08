# Session handover

## Current task — Prompt 03 reference data (2026-12-08)

Branch `arena/8d593eb4-mokama-v1`, based on `main` at `5cbc8ce`. Owner approval
"PROMPT 03 APPROVED IMPLEMENTATION" with D1–D8 (`docs/DECISIONS.md` D-03-01 to
D-03-15). Prompt 04 has **not** begun.

**Correction of stale state.** Earlier text in this file said PR #4 (Prompt 02)
was open. It is **MERGED** into `main` at `5cbc8ce`. The Prompt 02 history below
is kept as a record, but its "open" wording is superseded.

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

- First run on `1f19bce` failed 10 migration tests on py3.11 and py3.12. Cause: the
  fresh-database fixtures ran `CREATE DATABASE`, which needs CREATEDB. The fix
  (`a8450ff`) resets the owned `mokama_migrations_test` in place. See
  `docs/PROGRESS.md`, "Prompt 03 — evidence".
- Final head: see the PR. CI on the exact head is green for py3.11, py3.12,
  dependency audit and workflow syntax. Job logs were not retrievable from the
  sandbox.
- Redis 7 (the CI version) has not been run locally. Local runs use Redis 6.2.

### Known gaps (not verified)

- Not yet covered: `is_active`/`sort_order` on trades and categories; the settings
  DB-failure path; importer advisory-lock serialisation under concurrency; a
  data-bearing 0005 downgrade success path (the refusal path is tested); a grant
  comparison with 0003; the prod-refusal test asserts the exit code only.
- `HOLD_BUFFER_DAYS` = 5 is flagged unverified.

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
