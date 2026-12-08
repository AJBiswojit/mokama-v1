<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_F_escrow.md`

---

## PROMPT 14: Escrow flows (fund, release, refund, compensation, top-up, reconciliation)
**Depends on:** 13. **Read:** Part E9, E11, Part F (all), Part D5.

```text
TASK: Implement the complete escrow lifecycle on top of Prompt 13.

BUILD
1. Tranche state machine payments/tranches.py with exactly the states and transitions in F4/E6, row-locked, idempotent, writing ledger postings in the same transaction as the state change.
2. Funding: POST /jobs/{id}/funding/orders (Idempotency-Key required). Preconditions from F4. Creates the tranche PENDING_FUNDING with funding_deadline, queues create_order, returns checkout parameters (poll endpoint GET /payments/tranches/{id} until the order exists). Compute amounts server-side only; never trust amounts from the client. Show breakdown (wage, fee, total).
3. Funding mode: choose full_upfront vs per_day_tranche at booking by the rules in F2 (use settings; verify total hold fits PROVIDER_MAX_HOLD_DAYS; compute hold_until per tranche as shift end + HOLD_BUFFER_DAYS and reject or choose rolling funding if it exceeds the provider limit; if the cap shortens the dispute window below the minimum from settings, refuse full_upfront and use per_day_tranche).
4. Webhook handler for payment.captured: in ONE transaction tranche -> FUNDED, post P1, and if it is the job's required booking funding is fully confirmed move the job ACCEPTED_AWAITING_FUNDING -> BOOKED, call the actual work-row creation function from Prompt 12, cancel FUNDING_WINDOW_EXPIRE and FUNDING_REMINDER, schedule HOLD_EXPIRY_WARNING, notify both (booking_funded) and reveal contact details. Handle payment.failed, amount mismatch (refund + alert), late payment after expiry (auto-refund + notify), TRANCHE_FUNDING_EXPIRE.
5. Release: release_tranche(tranche_id, worker_amount, reason, actor) with outbox + provider call + webhook completion as in F4. Partial releases refund the remainder. Platform fee computed per settings and posted in P2. Notify the worker (payment_released) only after the provider confirms.
6. Refund: refund_tranche(...) full or partial with the same pattern; notify the employer.
7. Cancellation settlement: implement cancel_with_settlement from Prompt 10 using the rules table in E9 (full refund; 25% compensation; 50% after arrival). Use settings keys; compute in paise with explicit rounding (round half up, document it).
8. Compensation and top-up tranches (kinds compensation, topup) as in F4.
9. Rolling funding for per_day_tranche: FUND_NEXT_DAY_BY reminders, UNFUNDED handling, 24-hour cancellation of remaining days (hook called by Prompt 15).
10. Reconciliation (RECONCILE job) and LEDGER_VERIFY exactly as in F7; write reconciliation_runs/items; notify super_admins on any item.
11. Stuck-tranche detector and the admin service functions for payments console (list stuck, retry, manual release/refund with maker-checker: amounts at or above MANUAL_RELEASE_APPROVAL_THRESHOLD_PAISE need a second admin to approve; the same admin cannot do both steps; everything audited).
12. HOLD_EXPIRY_WARNING handler and the "extend hold" attempt through the provider.

TESTS: implement scenarios supported by current modules; track remaining F13 cases against Prompts 15–17, then require all as automated tests with the mock provider and the time-travel helper, plus: two simultaneous release attempts yield one payout, release crash recovery (kill the worker after commit, before the provider call), partial refund arithmetic with rounding, ledger invariants after every scenario, funding mode selection edge cases (1-day, 3-day, 10-day, hourly).
```


## V3 mandatory acceptance criteria
M3 funding predicate, operation-level settlement, late captures, reconciliation and rolling timers. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
