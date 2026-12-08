<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_G_api.md`

---

## PROMPT 08: Honour engine
**Depends on:** 07. **Read:** Part E8, Part D7 (honour_events), Part G7.

```text
TASK: Build the Honour Score engine.

BUILD
1. apply_event(user_id, role, event_type, job_id=None, dispute_id=None, reason=None, actor) in a service. Reads delta from settings (Part E8 table, all keys defined in Appendix A). Idempotency key: f"{event_type}:{job_id or dispute_id or 'na'}:{user_id}". Applying the same event twice changes nothing.
2. Clamp 0..100, compute the label, update the profile row and honour_events row in the same transaction, row-lock the profile first.
3. Admin adjustment: delta limited to +-10, reason required, writes audit log. Endpoint from G8.
4. GET /me/honour returns score, label, and the last 50 events with human-readable reason codes (translatable).
5. Notify the user on every change (type honour_changed).
6. Nightly HONOUR_VERIFY job: recompute from events, compare to the stored score, alert on mismatch, never auto-fix silently.
7. Counters kept in sync: jobs_completed, no_shows, no_responses (worker); jobs_completed, late_fundings (employer).
8. Export constants for event types in one enum so other modules cannot misspell them.

TESTS: idempotency, clamping at 0 and 100, label boundaries, concurrent applications on the same user, verify job detects a tampered score, dispute-lost vs dispute-won vs neutral outcomes apply to the correct party only.
```


## V3 mandatory acceptance criteria
Implement M6 sequential score replay, effective deltas, per-scope keys; appeal hooks. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
