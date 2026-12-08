<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_F_escrow.md`
- `docs/guide/PART_G_api.md`

---

## PROMPT 17: Disputes
**Depends on:** 16. **Read:** Part D6, Part E7, E8, E11, Part F4 (dispute freeze), Part G7, G8.

```text
TASK: Implement disputes end to end.

BUILD
1. Raise (POST /disputes): eligibility from E7 (job is BOOKED or later, caller is the worker or the employer of that job, within 72 hours after the day's payment event, no other open dispute on the same day/session). Categories from D6. Description 20-2000 chars.
2. On raise, in ONE transaction: create the dispute, set the related day/session DISPUTED, freeze the tranche (ON_HOLD_DISPUTE), cancel AUTO_APPROVE, schedule DISPUTE_RESPONSE_DUE (+24 h) and DISPUTE_SLA_24H/_48H/_72H, request a hold extension from the provider, notify the other party and the admins. Honour: no penalty for raising.
3. Messages and evidence: both parties can add text and photo evidence (file purposes dispute_evidence, max 5 files). Messages are append-only. Notify on each new item.
4. Response window: the other party has 24 h; after that the dispute proceeds without their response, marked response_overdue.
5. Admin side: queue sorted by sla_due_at, assign, detail with a timeline built from job_status_events, work day events, payment events and messages; decide with decision FAVOUR_WORKER, FAVOUR_EMPLOYER, SPLIT (split_worker_pct 0-100) or NEUTRAL, plus a mandatory note. Optional frivolous flag.
6. Decision execution in ONE transaction: compute the worker amount and employer amount in paise from the tranche (explicit rounding), call release_tranche and refund_tranche with separate idempotency references, move the day/session to PAID/CANCELLED accordingly, un-freeze, schedule next steps, notify both, apply honour by outcome (E8): loser -5, winner +2, neutral/near-50-50 both 0, frivolous raiser -3. The same decision applied twice has no effect.
7. Timers: DISPUTE_RESPONSE_DUE, DISPUTE_SLA_24H (remind assigned or all moderators), _48H (remind and flag amber), _72H (flag overdue, notify super_admin, daily digest while overdue). HOLD_EXPIRY_WARNING interplay: warn when a frozen tranche's hold_until is within 24 h.
8. After a decision, job state: if remaining days exist and the employer/worker keep working, job -> IN_PROGRESS; otherwise COMPLETED or CANCELLED per decision. Define and test each case.
9. Leave a clearly marked extension point for the AI summary (Prompt 19) without depending on it.

TESTS: eligibility matrix, freeze and un-freeze, concurrent raise by both parties (one dispute), decision execution arithmetic for 100/0, 0/100, 70/30, 50/50, odd amounts (rounding to paise), honour applied only to the right party, SLA timers via time-travel, admin cannot decide a dispute they raised themselves, double-decision idempotency.
```
