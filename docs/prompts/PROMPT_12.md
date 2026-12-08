<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_G_api.md`

---

## PROMPT 12: Job requests and booking steps
**Depends on:** 11. **Read:** Part E2, E3, E11 (REQUEST_EXPIRE, FUNDING_*), Part D3, Part G4.

```text
TASK: Build job requests: send, accept, reject, withdraw, expire, and the move to "awaiting funding".

BUILD
1. POST /jobs/{id}/requests (employer): in ONE transaction lock the job row, verify OPEN, verify worker eligibility (active, available, no date overlap, not already asked for this job), create job_requests PENDING with expires_at = now + REQUEST_TTL (10 min from settings), move job to REQUEST_PENDING, schedule REQUEST_EXPIRE, notify the worker (request_received).
2. Accept (worker): lock job then request. If still PENDING and not expired: request ACCEPTED, job -> ACCEPTED_AWAITING_FUNDING, set assigned_worker_id, honour +2 if response under 5 min, cancel REQUEST_EXPIRE, schedule FUNDING_WINDOW_EXPIRE (2 h) and FUNDING_REMINDER (1 h), notify the employer (request_accepted / funding_needed). If PAYMENT_MODE=ESCROW and REQUIRE_PAYOUT_BEFORE_ACCEPT is true, refuse with code PAYOUT_ACCOUNT_REQUIRED unless the worker's payout account is verified.
3. Reject (worker): request REJECTED, job -> OPEN, no penalty, notify.
4. Withdraw (employer): only while PENDING.
5. REQUEST_EXPIRE handler: if still PENDING, request EXPIRED, job -> OPEN, record NO_RESPONSE for diagnostics only; no score penalty, notify both.
6. FUNDING_WINDOW_EXPIRE handler: if the job is still ACCEPTED_AWAITING_FUNDING and booking funding predicate is not satisfied, refund any captured funds durably, release the worker, job -> OPEN or EXPIRED, employer honour -2, notify both. Funding itself is built in Prompt 14.
7. If PAYMENT_MODE=RECORD_ONLY, skip the funding step: acceptance moves the job directly to BOOKED and creates the work rows (implement minimal real row creation here; Prompts 15/16 add transitions).
8. Employer or worker can read their requests (G4). A worker sees only PENDING requests that have not expired.

CONCURRENCY (must be proven by tests):
- 50 parallel accept calls on one request: exactly one wins, the others get REQUEST_NOT_PENDING.
- Two employers sending requests for the same job at the same time: exactly one succeeds.
- Two jobs for one worker on overlapping dates: the second accept fails with WORKER_BUSY (from the EXCLUDE constraint, mapped to a friendly error).
- Accept and expire racing at the deadline: exactly one outcome.

TESTS: all of the above plus honour deltas, notification emission, timers created and cancelled correctly, and an end-to-end test through the time-travel helper (request, no answer, 10 minutes later the job is OPEN again and the worker score is unchanged).
```


## V3 mandatory acceptance criteria
Create real assignment/reservation/work rows and deadline predicate; record-only disclosure. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
