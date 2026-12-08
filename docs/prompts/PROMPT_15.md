<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_G_api.md`

---

## PROMPT 15: Per-day work execution
**Depends on:** 14. **Read:** Part D4, Part E4, E9, E11, Part G6.

```text
TASK: Implement the per-day work flow end to end.

BUILD
1. create_work_days(job): called when the job becomes BOOKED. Reuse work rows created by Prompt 12; do not recreate them. One work_days row per date in each assignment with the agreed wage. Link the funded tranche(s) to their days.
2. State machine work/per_day.py for ALL transitions in E4 (SCHEDULED, UNFUNDED, WORKER_ARRIVED, ARRIVAL_CONFIRMED, WORK_FINISHED, APPROVED, AUTO_APPROVED, ABSENT, NO_SHOW, CANCELLED, DISPUTED, PAID), each with lock, event, timers, notifications, honour hooks, and ledger/escrow calls.
3. Endpoints (G6): arrive (allowed from start_time minus 60 min on the work date), confirm-arrival, finish (from shift end minus 60 min), approve (optional bonus up to a settings cap, bonus goes to a top-up tranche), mark-absent, report-no-show, wage-proposals create/accept/reject.
4. Timers (all must have handlers and tests): ARRIVAL_AUTO_CONFIRM (+30 min), NO_SHOW_REMINDER (+2 h), NO_SHOW_DECLARE (+4 h: day NO_SHOW, refund the tranche, worker honour -8, notify, ask employer to reopen or cancel with a 24 h decision timer; if no decision, the job is reopened automatically), APPROVAL_REMINDER_12H/_22H, AUTO_APPROVE (+24 h: AUTO_APPROVED then release; employer honour -1 as in E8), WAGE_PROPOSAL_EXPIRE.
5. Wage proposals: reduce or bonus. Worker accepts -> release the reduced amount and refund the difference; worker rejects -> employer may raise a dispute; silence by the worker expires the proposal; release full wage at the original review deadline unless a valid dispute freezes it.
6. Approve -> release_tranche -> after provider confirmation set PAID (via webhook completion callback). When every work day is PAID, ABSENT, NO_SHOW (resolved) or CANCELLED, derive job outcome; reward only actual completed paid work, employer +3 only if every relevant funding and approval was on time.
7. Dispute integration: a DISPUTED day blocks approve/auto-approve; Prompt 17 resolves it.
8. UNFUNDED handling and the 24-hour remaining-days cancellation from Prompt 14.
9. Optional location check (settings LOCATION_CHECK_ENABLED, default false): if enabled, accept lat/lng with arrive, compute distance to the job site, store ONLY within_radius and rounded distance, never raw coordinates. Failure to get location never blocks arrival; it only flags it.
10. RECORD_ONLY mode: approve marks the day APPROVED, then both sides confirm "paid outside the app" (worker confirm endpoint); keep work approval states shared; external payment confirmation remains independent.

TESTS (time-travel): full multi-day happy path; worker arrives, employer silent, auto-confirm; no arrival -> reminder -> no-show -> refund -> honour -8 -> employer decision -> auto reopen; finish -> employer silent 24 h -> auto-approve + release; wage reduction accepted and rejected paths; day UNFUNDED path; job completes exactly once; honour events applied exactly once; every timer cancelled when no longer needed.
```


## V3 mandatory acceptance criteria
M4 external obligations and M5 daily recovery, correct no-show and cancellation rules. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
