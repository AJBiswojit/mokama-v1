<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_G_api.md`

---

## PROMPT 11: Discovery, ranking, match blasts, job feed
**Depends on:** 10. **Read:** Part E12, Part D3 (job_interests, match_blasts), Part G4.

```text
TASK: Build worker search, ranking, match blasts, job feed and interests.

BUILD
1. GET /workers/search (employer only): filters trade, district, block, pincode, min_honour, available_only (default true); eligibility filter and ranking formula exactly as in E12. Implement as a SQL query with computed score and a stable cursor. Include a debug mode (admin only) that returns the score breakdown.
2. Reliability uses the last 90 days of events; implement with an indexed query or a periodically refreshed summary column. Document the choice.
3. Match blast (async task triggered by job_created): select the top 5 eligible workers by tiers (block, then district, then pincode area), skip workers who reached the daily blast cap, write match_blasts rows (unique per job + worker), send match_blast_new_job notifications. Never include phone numbers.
4. GET /jobs/feed (worker): open jobs in the worker's district and trades, sorted by recency and proximity, excluding jobs the worker has already been asked for or is interested in. Flag WORKER_BROWSE_ENABLED in settings (default true).
5. Interests: POST/DELETE /jobs/{id}/interest, daily cap 20, GET /jobs/{id}/interests for the employer (ranked with the same score). Notify the employer (interest_received), batching if more than 3 arrive within 10 minutes.
6. Cache nothing that is user-specific. Add the indexes needed for these queries and prove them with EXPLAIN notes in docs/PERFORMANCE.md.

TESTS: ranking order on a fixed dataset, newcomer boost, busy workers excluded (overlap), suspended excluded, no repeated blasts, tier fallback, interest caps, feed excludes irrelevant trades, response never leaks private fields.
```


## V3 mandatory acceptance criteria
M6 ranking, blocks and availability expiry; stable cursor and verified reliability. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
