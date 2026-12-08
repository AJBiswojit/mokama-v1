<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_G_api.md`
- `docs/guide/APPENDICES.md`

---

## PROMPT 03: Reference data
**Depends on:** 02. **Read:** Part D2, Part G3, Appendix B.

```text
TASK: Build reference data loading and the public reference endpoints.

BUILD
1. scripts/import_locations.py: import states, districts, blocks (and optional pincodes) from CSV files I will provide in data/locations/. Document the expected CSV columns in docs/DATA_IMPORT.md (state_code, state_name_en, district_name_en, block_name_en, optional hi/or names, optional pincode). The import is idempotent (upsert) and prints counts. Do not invent location data.
2. scripts/seed_reference.py: seed trades and employer categories from Appendix B (names in en/hi/or; mark Hindi and Odia names as "needs review" in a column or comment so a human checks them).
3. settings seed: insert every default from Appendix A into the settings table with descriptions.
4. Endpoints from G3 with ETag and Cache-Control, active items only, sorted by sort_order / name.
5. GET /ref/config returns the public timers and limits (request TTL, funding window, review windows, OTP resend cooldown, max trades per worker, minimum age) read from settings, so the frontend never hard-codes them.
6. Settings service: typed getters with 60-second in-process cache and cache busting through Redis pub/sub when a setting changes.

TESTS: importer idempotency, endpoint filtering, ETag 304, settings cache refresh, ref/config shape.
```


## V3 mandatory acceptance criteria
Validate location hierarchy; no invented official reference data; seed M defaults. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
