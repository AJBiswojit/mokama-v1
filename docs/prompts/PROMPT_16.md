<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_G_api.md`

---

## PROMPT 16: Hourly work execution
**Depends on:** 15. **Read:** Part D4 (hourly_sessions), Part E5, E9, E11, Part G6.

```text
TASK: Implement the hourly flow.

BUILD
1. create_hourly_session(job) on BOOKED. The funded tranche equals max_hours x rate.
2. State machine work/hourly.py for the E5 states: SCHEDULED, ON_THE_WAY, CLOCKED_IN, CLOCKED_OUT, APPROVED, AUTO_APPROVED, NO_SHOW, DISPUTED, PAID, CANCELLED.
3. Endpoints: on-the-way (optional), clock-in, confirm-clock-in (employer; auto-confirm after 30 min), clock-out, approve (employer supplies approved_minutes; allowed range worked_minutes +-60; anything larger must go through a wage proposal).
4. Pay calculation in integer arithmetic: minutes x rate_per_hour_paise / 60 with explicit rounding (round half up) and a cap at the funded amount. Show worked time and amount to both before approval. Compute worked_minutes on the server clock only.
5. If the worker worked beyond the funded cap, the employer may fund a top-up tranche; unpaid overage is never silently dropped: show it and let the worker raise a dispute.
6. Timers: NO_SHOW_REMINDER (+2 h), NO_SHOW_DECLARE (+4 h, full refund, worker -8), AUTO_APPROVE (+24 h after clock-out, employer -1), reminders at 12 h and 22 h.
7. Completion: after PAID, job -> COMPLETED, honour +5 worker, +3 employer (once).
8. Disputes block approval and auto-approval.

TESTS: minute and rounding table tests, cap behaviour, +-60 minute rule, top-up path, auto-approve, no-show, double clock-in rejected, clock-out before clock-in rejected, concurrent approve and auto-approve produce one release.
```
