<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_C_architecture.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`

---

## PROMPT 09: Scheduler (deadline engine)
**Depends on:** 08. **Read:** Part E11 (all timers and the exact algorithm), Part D7, Part C1.

```text
TASK: Build the scheduler exactly as specified in Part E11.

BUILD
1. scheduled_actions repository: schedule(action_type, entity_type, entity_id, run_at, payload) that is idempotent (unique on type + entity while pending/running), cancel(action_type, entity_id), reschedule(...). These run inside the caller's transaction so the timer and the state change commit together.
2. Handler registry: @handler("REQUEST_EXPIRE") style. Handler contract: load the entity with a lock, check the state, do nothing if the state has moved on (mark done with note "noop"), otherwise apply the transition via the module's state-machine function.
3. Loop in workers/scheduler_loop.py: every 15 s claim up to 50 due rows with FOR UPDATE SKIP LOCKED, set running + locked_until (2 min), commit, run, mark done/failed. Backoff 30 s, 2 min, 10 min, 1 h. After 6 attempts mark failed and notify admins (stuck_payment or generic alert).
4. Heartbeat: set a Redis key every 15 s; /readyz fails if older than 60 s. Add a metric for scheduler lag (now - oldest due run_at).
5. Register EVERY action type listed in E11. For future modules declare handler ownership and status in the timer manifest. Never schedule an unimplemented action. Module gate checks implemented handlers; production release gate requires every handler implemented and tested.
6. Daily jobs: OTP_LOG_PURGE, RETENTION_JOBS, LEDGER_VERIFY, HONOUR_VERIFY, RECONCILE scheduled with a cron-like helper (IST times).
7. Time-travel test helper: advance FrozenClock and run scheduler.tick() synchronously.

TESTS: two scheduler instances running together never run the same action twice, crash mid-run is recovered after locked_until, duplicate schedule calls create one row, cancel works, handlers are noop-safe when the state has changed, heartbeat failure fails /readyz.
```


## V3 mandatory acceptance criteria
M8 timer manifest and leases, module/release gates; future handlers cannot execute. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
