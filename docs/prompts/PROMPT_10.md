<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_G_api.md`

---

## PROMPT 10: Jobs
**Depends on:** 09. **Read:** Part D3, Part E2, E9, Part G4.

```text
TASK: Build the Jobs module (create, view, edit, cancel, expire, moderate).

BUILD
1. POST /jobs: employer must have an active employer role. Validate: title 5-100 chars, trade exists, dates (start >= today IST, end >= start, max span from settings default 30 days), per-day wage > 0 and not above a sanity cap from settings, per-hour rate and max_hours, location chain valid. Generate job code JOB-YYYY-NNNNNN from a database sequence. Status OPEN. Schedule JOB_EXPIRE. Trigger the match blast (Prompt 11 will implement; for now emit an outbox event job_created).
2. State machine module jobs/state.py implementing ALL transitions in E2 with locking, event rows in job_status_events, and timer scheduling/cancellation. No other module may update jobs.status directly: they call this module.
3. PATCH /jobs/{id}: allowed only while OPEN and never after a request was sent. Log every change in job_status_events meta.
4. Cancel (employer or worker) with reason code. Cancellation money consequences are defined in E9; implement the state change and a service hook cancel_with_settlement(job, actor) that Prompt 14 completes. Until then it must refuse to cancel a job that has funded tranches (raise a clear error) so money is never orphaned.
5. Visibility rules: OPEN jobs are visible to workers in the feed (Prompt 11) with the employer name, area (block level), trade, dates, pay. Exact address and phone numbers are hidden. After the job is BOOKED (first tranche funded), the assigned worker and the employer see each other's phone numbers and the exact address. Everyone else never sees them.
6. GET /me/jobs with filters, cursor pagination; GET /jobs/{id} with role-aware field masking (tested).
7. Moderation: is_hidden flag, admin hide/unhide endpoints (implemented in Prompt 18).
8. JOB_EXPIRE handler: OPEN jobs with no activity after start date or 30 days become EXPIRED; notify employer.

TESTS: validation matrix, state transition table test (every allowed and every forbidden transition), edit rules, masking per role and per state, expiry via scheduler, job cannot target the employer as the worker.
```


## V3 mandatory acceptance criteria
Assignment history, immutable terms, explicit shifts, cancellation of unworked dates, safety fields. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
