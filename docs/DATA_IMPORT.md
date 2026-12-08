# Reference data import and seeding (operator guide)

This guide covers the two operator commands that load reference data:
`make seed` (trades, employer categories and default settings) and
`make import-locations` (states, districts and blocks). They run through the
migration or seed connection, never the runtime role (`mokama_app` has no write
access to reference data; see `docs/SCHEMA_INVENTORY.md`). Decisions are recorded
in `docs/DECISIONS.md` D-03-01 to D-03-15.

## Production geography is incomplete

**No verified Odisha geography is in this repository.** The importer is built and
tested against a synthetic fixture only. Until a verified LGD export is imported,
any feature that needs real districts or blocks is blocked. Do not treat the
launch district as known, and do not add districts or codes by hand.

## 1. Seeding (`make seed`)

```bash
make seed
```

Equivalent to `.venv/bin/python scripts/seed_reference.py`. It seeds:

- 15 trades and 10 employer categories from Appendix B, keyed by stable slugs.
  Hindi names are supplied as machine translations and are `unreviewed`. Odia
  names are NULL and marked `missing`.
- 58 settings from the registry with their defaults.

Rules:

- **Idempotent.** A rerun reports zero inserts and zero updates, and UUIDs do not
  change.
- **Operator values survive.** A setting changed by an operator, and any reviewed
  translation, is never overwritten. It is counted as `preserved`.
- **Nothing is deleted.** A row absent from the code is counted as `absent`.
- **Env-only keys are refused.** If an env-only key (for example `AI_ENABLED`) is
  found in the `settings` table, the whole run is rejected and nothing is written.
- **Dry run.** `.venv/bin/python scripts/seed_reference.py --dry-run` plans and
  reports without writing.

Exit status: `0` success (including a no-op rerun), `1` refused (nothing written),
`3` operational failure (database or Redis unreachable). Output is JSON with the
per-entity counts.

## 2. Importing geography (`make import-locations`)

```bash
make import-locations                                  # reads data/locations
make import-locations DATASET_DIR=/secure/lgd/2026-12  # another directory
make import-locations DRY_RUN=1                        # validate and plan only
```

Equivalent to `.venv/bin/python scripts/import_locations.py --dataset-dir <dir>`
with `--dry-run` where requested. The default directory `data/locations/` is not
committed (it is for the operator's verified export).

### Dataset layout

```
<dataset-dir>/
  manifest.json
  states.csv
  districts.csv
  blocks.csv
```

### Manifest (`manifest.json`)

| Field | Rule |
| --- | --- |
| `manifest_version` | Must be `1`. |
| `dataset_id` | Lower-case slug, 3–64 characters: `[a-z0-9][a-z0-9-]{2,63}`. |
| `identifier_system` | Must be `"LGD"`. LGD is canonical (D2). |
| `synthetic` | Boolean. `true` for test data only. |
| `source.name` | Non-empty. Who published the data. |
| `source.version` or `source.retrieved_on` | At least one. `retrieved_on` is `YYYY-MM-DD`. |
| `files.states` / `files.districts` / `files.blocks` | Each has `path` (a bare file name, no directories), `sha256` (64 lower-case hex) and `records` (the exact data-row count). |

The importer checks each file's SHA-256 **before parsing it**. Any mismatch
rejects the run.

### CSV contract

- UTF-8 (a byte-order mark is accepted). Header row required, with the exact
  column names below. Missing or extra columns are rejected. There is no pincode
  column (D3).
- Every field is trimmed and NFC-normalised. Control characters are rejected.
- A name must be non-empty and at most 120 characters.
- Codes are digits only, 1 to 16 characters.

| File | Columns |
| --- | --- |
| `states.csv` | `lgd_state_code`, `state_code`, `name_en`, `name_hi`, `name_or`, `census_2011_state_code` |
| `districts.csv` | `lgd_state_code`, `lgd_district_code`, `name_en`, `name_hi`, `name_or`, `census_2011_district_code` |
| `blocks.csv` | `lgd_state_code`, `lgd_district_code`, `lgd_block_code`, `name_en`, `name_hi`, `name_or` |

- `state_code` is 2–4 capital letters, unique (the human code used by the app).
- `name_hi` and `name_or` may be empty. Empty means "no translation", not "same as
  English".
- The `census_2011_*` columns are optional and stored in their own namespace. They
  are never mixed with LGD codes. Census **sub-districts are never blocks**, and a
  Census file is not an accepted input.

### What the importer validates before writing

All of these are checked across the whole dataset. Any problem rejects the run and
all problems are reported together:

- manifest fields, checksums and record counts;
- exact headers, field counts, required values, name length, control characters;
- duplicate LGD codes, duplicate state codes, duplicate Census codes;
- a district whose state is not in `states.csv`;
- a block whose district is not in `districts.csv`, or whose state does not match
  its district's state;
- a duplicate name among siblings (within a state for districts; within a district
  for blocks);
- a synthetic dataset without `--allow-synthetic`, or any synthetic dataset in
  `APP_ENV=prod`.

### How rows are matched and written

1. The whole plan is built in one transaction under an advisory lock, so two
   operators cannot interleave writes.
2. A row is matched by **LGD code** first.
3. A natural-key fallback (state code; district name within the state; block name
   within the district) is used only when it finds exactly one row and no external
   identity conflicts. Otherwise the run is rejected as ambiguous.
4. Matched rows keep their **UUID** and their parent. Parents are never moved.
5. An English name correction is applied to a matched row. A reviewed translation
   is never overwritten (counted as `preserved`).
6. Rows absent from the file are counted as `absent`. They are **never deleted or
   deactivated**.
7. Any rejection commits nothing. Exit status is `1`.

### Report

The run prints JSON with `inserted`, `updated`, `unchanged`, `preserved` and
`absent` per entity (`states`, `districts`, `blocks`), the manifest summary, any
warnings, and `invalidation_published`. A real run that changed data publishes a
settings-cache invalidation after the commit, so running processes pick up changes
within a moment, and within 60 seconds at worst.

Exit status: `0` success (a rerun reports only `unchanged`), `1` refused, `2`
usage error (for example `--allow-synthetic` in prod), `3` operational failure.

## 3. Verifying an import

1. `make import-locations DRY_RUN=1` and read the counts.
2. `make import-locations`.
3. `make import-locations` again. Every entity must show `inserted: 0`,
   `updated: 0`.
4. `curl -s https://<host>/api/v1/ref/states` returns only active states.

## 4. Adding a verified dataset (checklist)

- [ ] The data comes from a verified LGD export (not from memory, not from a
      search snippet).
- [ ] `manifest.json` records the real source, version or retrieval date, and
      counts, with a correct checksum for every file.
- [ ] `identifier_system` is `"LGD"`; `synthetic` is `false`.
- [ ] Dry run has no rejections; the counts are the expected totals.
- [ ] A rerun of the real import shows zero changes.
- [ ] `docs/PROGRESS.md` and `docs/HANDOVER.md` are updated to record which
      dataset was imported and that production geography is no longer incomplete.

## Limitations

- The importer does not verify the official content of a dataset. It checks the
  contract, checksums and internal consistency only.
- No pincode data is imported (D3).
- Odia names are not supplied by the repository. They must be reviewed by a
  person before being marked `reviewed`. The importer does not mark anything
  reviewed.
- The synthetic fixture (`tests/fixtures/locations_synthetic/`) contains invented
  data for tests. It must never be imported into production.
