> V3: read [Part M](PART_M_v3_contracts.md) alongside this part. It supersedes conflicting legacy wording.

# PART E: STATE MACHINES, TIMERS, RULES, RANKING

Every transition below must be implemented as one function: lock row → check current state → check actor → apply change → write event → schedule or cancel timers → write outbox event → commit. Any other transition is rejected with `INVALID_STATE_TRANSITION`.

## E1. Account (user role) states

| From | To | Trigger | Notes |
|---|---|---|---|
| (none) | phone_verified | OTP verified | User row created on the first successful OTP |
| phone_verified | profile_incomplete / under_review | Profile saved / submitted | Submit needs all required fields (Part E10) |
| under_review | active | Auto-pass rules or admin approve | Email or message sent |
| under_review | rejected | Admin reject (reason mandatory) | User can fix and resubmit |
| active | suspended | Admin or risk engine | Read-only login, appeal allowed |
| suspended | active | Admin | Reason logged |
| any | deleted | User request or admin | See Part J retention |

**Auto-pass rules** (config `AUTO_APPROVE_ENABLED`, default true): approve automatically when profile is complete, phone not on a risk list, no duplicate document or device flags, and age is 18+. Everyone else goes to the admin queue. Admin queue has a 24-hour target. At 20 hours, a reminder goes to admins. At 24 hours it is marked `overdue` and shows red.

## E2. Job states

```text
OPEN ──send request──> REQUEST_PENDING ──worker accepts──> ACCEPTED_AWAITING_FUNDING
  ^                         |                                     |
  |<── reject / expire ─────┘                                     | employer satisfies booking funding predicate
  |<── funding window missed (worker released) ───────────────────┤
                                                                  v
CANCELLED <── cancel (rules in E9) ── BOOKED ──work begins──> IN_PROGRESS ──all paid──> COMPLETED
                                         |                          |
                                         └── no-show ──> OPEN or CANCELLED (employer choice)
                                                                    └── dispute ──> DISPUTED ──resolved──> IN_PROGRESS / COMPLETED / CANCELLED
OPEN ── start date passed with no worker / 30 days idle ──> EXPIRED
```

| Transition | Who | Rules and side effects |
|---|---|---|
| OPEN → REQUEST_PENDING | Employer | Creates `job_requests` row (PENDING, expires in 10 min). Locks job row. Fails if another PENDING exists or the worker is busy on those dates. Schedules `REQUEST_EXPIRE`. |
| REQUEST_PENDING → ACCEPTED_AWAITING_FUNDING | Worker | Sets `assigned_worker_id`. Honour +2 if response under 5 minutes. Schedules `FUNDING_WINDOW_EXPIRE` (default 2 hours). Sends funding link to employer. |
| REQUEST_PENDING → OPEN | Worker rejects, or timer | Reject: no penalty. Expire: worker honour unchanged. |
| ACCEPTED_AWAITING_FUNDING → BOOKED | System, on confirmed funding | Creates `work_days` or the hourly session. Schedules start-of-work timers. |
| ACCEPTED_AWAITING_FUNDING → OPEN | Timer | Employer did not fund in time. Worker released. Employer honour −2. |
| BOOKED → IN_PROGRESS | System | On first arrival or clock-in. |
| IN_PROGRESS → COMPLETED | System | When every work day / session is PAID or resolved. |
| any active → DISPUTED | Either party | Only after BOOKED. See E7. |
| OPEN → EXPIRED | Timer | Start date passed, or 30 days idle. |
| any → CANCELLED | See E9 | Refund rules apply. |

**Concurrency:** two employers cannot claim one worker, and one job cannot go to two workers. This is guaranteed by the row lock, the partial unique index on pending requests, and the `EXCLUDE` constraint in Part D3. Write a test that fires 50 parallel accepts.

## E3. Job request states
`PENDING → ACCEPTED | REJECTED | EXPIRED | WITHDRAWN`. Employer may withdraw while PENDING. Each worker can be asked once per job.

## E4. Per-day work day states

```text
SCHEDULED ─arrive─> WORKER_ARRIVED ─confirm (employer or 30 min auto)─> ARRIVAL_CONFIRMED
   |                                                                          |
   | no arrival by start+4h                               worker taps "work finished"
   v                                                                          v
NO_SHOW                                                              WORK_FINISHED
                                                    employer approves, or 24h auto ──> APPROVED / AUTO_APPROVED ──release──> PAID
                                                    employer disputes ──> DISPUTED
                                                    employer proposes reduction ──> wage_proposals flow
```

- **Arrive:** worker taps "I have arrived" on or after `start_time − 60 minutes` on `work_date`.
- **Arrival confirm:** employer confirms. If silent for 30 minutes, the system auto-confirms. Employer can still dispute later.
- **No-show timers:** at `start + 2h` both parties get a reminder if no arrival. At `start + 4h`, if still no arrival, the system marks `NO_SHOW`, refunds that day's tranche to the employer, worker honour −8 (config), and asks the employer: reopen the job or cancel it.
- **Worker finishes:** worker taps "work finished" (allowed from shift end − 60 min). Starts a **24-hour employer review window**.
- **Employer approves** (full agreed wage, or with a bonus) → release the tranche to the worker.
- **Employer silent for 24 hours** → `AUTO_APPROVED` → release. Reminders at 12 hours and 22 hours.
- **Employer wants to pay less** → must create a `wage_proposal` (kind=reduce). The worker has 24 hours to accept or reject. Accept → release the reduced amount, refund the rest. Reject or silence → the employer can raise a dispute; silence by the worker alone does not reduce pay (the proposal expires and full wage is released).
- **Absent day inside a multi-day job:** if the worker does not arrive but the employer wants to continue, the employer marks the day `ABSENT`: tranche refunded, no penalty for ABSENT if the worker told the employer in advance (flag `worker_notified_absence`), otherwise treated as `NO_SHOW`.

## E5. Hourly session states

```text
SCHEDULED ─(optional) on the way─> ON_THE_WAY ─clock in─> CLOCKED_IN ─(employer confirm or 30 min auto)
                                                              |
                                                       clock out ─> CLOCKED_OUT ──24h review──> APPROVED / AUTO_APPROVED ──release──> PAID
```

- Funded cap = `max_hours × rate_per_hour_paise`. Pay = `round_half_up(min(worked_minutes, funded_minutes) × rate_per_hour_paise / 60)`; outstanding overage tracked separately.
- Any reduction of recorded minutes requires an accepted `wage_proposal` or dispute decision. Increases above the funded cap need a top-up tranche (E9).
- No-show: clock-in not recorded by `start + 2h` (reminder) and `start + 4h` (auto no-show, refund unearned funds).

## E6. Escrow tranche states
See Part F. Short form: `PENDING_FUNDING → FUNDED → RELEASING → RELEASED`, with side exits `REFUNDING → REFUNDED`, `PARTIALLY_RELEASED`, `ON_HOLD_DISPUTE`, `FAILED`, `EXPIRED`.

## E7. Dispute states
`OPEN → AWAITING_RESPONSE → UNDER_REVIEW → RESOLVED → CLOSED`, plus `ESCALATED`.
- A pre-settlement financial dispute freezes only uncommitted funds and cancels the corresponding auto-release timer; post-settlement complaints do not reverse paid money.
- Other party has 24 hours to respond (`response_due_at`). Both can add messages and photo evidence.
- **SLA:** 72 hours from raising. Real timers: reminder to admins at 24h and 48h, `overdue_flagged_at` at 72h, notification to super_admin, and a daily digest while overdue.
- Admin decision: FAVOUR_WORKER, FAVOUR_EMPLOYER, SPLIT (percentage to worker), NEUTRAL (no one at fault; default 50/50 only if admin chooses it).
- After a decision: payout instructions are created through the escrow module, honour changes are applied by outcome (E8), and both parties are notified.
- **Provider hold risk:** if the provider limits how long money can be held, a dispute must be resolved before that date. The system warns admins when `hold_until − now < 24 hours` on any frozen tranche.
- Financial disputes are allowed from BOOKED until release/refund is committed; complaints may be raised for 72 hours after settlement or external payment confirmation, without limiting statutory rights.

## E8. Honour score rules

Start at 50. Range 0 to 100. Labels: 85+ Excellent, 70-84 Good, 50-69 Average, 30-49 Below Average, under 30 Poor. All values are in `settings` and editable by super_admin.

| Event | Who | Change |
|---|---|---|
| Job completed | Worker | +5 |
| Accepted within 5 minutes | Worker | +2 |
| No response to request (expired) | Worker | 0 |
| Worker no-show | Worker | −8 |
| Worker cancels after booking | Worker | −6 |
| Funded and approved on time | Employer | +3 |
| Funding window missed | Employer | −2 |
| Employer cancels less than 12 hours before start (after booking; not at exactly 12 hours) | Employer | −3 |
| Employer silent past the review window (auto-approve used) | Employer | −1 |
| Dispute raised | Either | **0** (no penalty for raising) |
| Dispute lost | Loser | −5 |
| Dispute won | Winner | +2 |
| Dispute neutral or split near 50/50 | Both | 0 |
| Dispute marked frivolous by admin | Raiser | −3 |
| Admin adjustment | Either | ± up to 10, reason required |

- Every change writes an `honour_events` row with an idempotency key. Applying the same event twice does nothing.
- Daily recalculation job checks that each score equals the chronological replay of effective deltas, clamped after each event. Log and alert on mismatch.
- Scores never hide the reason: the user sees "why did my score change" in their history.

## E9. Money rules (cancellations, refunds, adjustments)

| Situation | Rule (default) |
|---|---|
| Employer cancels before the worker accepts | Nothing funded, no cost |
| Employer cancels after funding, more than 12 hours before start | Full refund |
| Employer cancels after funding, at or within 12 hours of start | Worker gets `CANCEL_LATE_COMP_PCT` (default 25%) of the first day's wage, rest refunded |
| Employer cancels after the worker has arrived | Worker gets `CANCEL_AFTER_ARRIVAL_PCT` (default 50%) of that day's wage |
| Worker cancels after booking | Pay earned wages; refund only unearned funds, reopen future unworked dates separately or cancel |
| Worker no-show | Full refund of that day, job reopens or cancels (employer's choice) |
| Employer no-show (worker arrived, employer unreachable) | Open dispute; expedite human review; never auto-release a disputed tranche solely because of silence |
| Employer wants a bonus or more hours | Creates a `topup` tranche; worker's extra pay releases with the same approval |
| Employer wants to pay less | Only through an accepted `wage_proposal` or a dispute decision |
| Advance payment | Not in version 1. Escrow replaces the need for it. |
| Partial completion of a multi-day job | Each day is its own tranche. Finished days are paid. Unfinished days are refunded. |

Exactly 12 hours before start is in the E9 compensation window, but not in the E8 employer Honour window. The Honour penalty applies only when less than 12 hours remain; no penalty applies at equality.

## E10. Required fields before "submit for review"
- **Worker:** name, date of birth (18+), primary trade, state/district/block, experience years, at least one verified phone, consent records (privacy notice and terms), language.
- **Employer individual:** name, location (state/district/block), consent records.
- **Employer organisation:** the above plus organisation name, contact person name and role.
- Documents, photo, GST and labour licence are optional badges (verification level 1 or 2).
- A worker needs a **payout account** (verified UPI or bank through the provider) before their first funded booking can start. Prompt for it at the first request acceptance, not at signup.

## E11. All timers (every one must exist in the scheduler)

| Action type | Starts when | Runs at | What it does |
|---|---|---|---|
| `REQUEST_EXPIRE` | Request sent | +10 min | Expire request, honour unchanged, reopen job |
| `FUNDING_WINDOW_EXPIRE` | Worker accepts | +2 h | Release worker, employer −2, reopen job |
| `FUNDING_REMINDER` | Worker accepts | +1 h | Remind employer |
| `ARRIVAL_AUTO_CONFIRM` | Worker marks arrival | +30 min | Auto-confirm |
| `NO_SHOW_REMINDER` | Work start time | +2 h | Remind both |
| `NO_SHOW_DECLARE` | Work start time | +4 h | Mark no-show, refund day |
| `APPROVAL_REMINDER_12H` / `_22H` | Work finished | +12 h / +22 h | Remind employer |
| `AUTO_APPROVE` | Work finished | +24 h | Approve and release |
| `WAGE_PROPOSAL_EXPIRE` | Proposal sent | +24 h | Expire proposal |
| `DISPUTE_RESPONSE_DUE` | Dispute raised | +24 h | Mark response overdue |
| `DISPUTE_SLA_24H` / `_48H` / `_72H` | Dispute raised | +24/48/72 h | Admin reminders, overdue flag, escalate |
| `HOLD_EXPIRY_WARNING` | Tranche funded | `hold_until − 24 h` | Warn admin and employer |
| `TRANCHE_FUNDING_EXPIRE` | Order created | +30 min | Expire unpaid payment order |
| `TRANCHE_STUCK_CHECK` | Release or refund started | +30 min | Alert and retry |
| `JOB_EXPIRE` | Job posted | start date end or +30 d | Expire open job |
| `APPROVAL_QUEUE_SLA_20H` / `_24H` | Account submitted | +20 h / +24 h | Admin reminder and overdue flag |
| `OTP_LOG_PURGE`, `RETENTION_JOBS` | Daily | 02:00 IST | Retention clean-up (Part J) |
| `LEDGER_VERIFY`, `HONOUR_VERIFY`, `RECONCILE` | Daily | 03:00 IST | Integrity checks (Part F7) |

**Scheduler algorithm (must be exactly this):**
1. Every 15 seconds: `SELECT ... FROM scheduled_actions WHERE status='pending' AND run_at <= now() ORDER BY run_at LIMIT 50 FOR UPDATE SKIP LOCKED`.
2. Mark `running`, set `locked_until = now() + 2 min`, commit.
3. Run the handler. The handler **re-reads the entity and checks the state first**. If the state has already moved on, mark the action `done` with note `noop`. This makes late or duplicate runs harmless.
4. On success `done`. On error, increment `attempts`, back off (30 s, 2 min, 10 min, 1 h), and after 6 attempts mark `failed` and alert.
5. Actions stuck in `running` past `locked_until` are picked up again.
6. When a state change makes a timer pointless (for example the employer approves), cancel it (`status = cancelled`).
7. The `/readyz` endpoint fails if the scheduler's heartbeat (a Redis key refreshed every 15 s) is older than 60 seconds.

## E12. Discovery and ranking

**Eligibility filter (all must be true):** role active, worker `is_available`, trade matches, no booking overlap with the job dates, not previously asked for this job, not suspended.

**Location tiers:** tier 1 same block, tier 2 same district, tier 3 same pincode area outside the district (config).

**Score (0 to 100), computed in SQL or in service code, deterministic and explainable:**

```text
score = 35 * honour/100
      + 25 * proximity            (block 1.0, pincode 0.7, district 0.6, else 0.2)
      + 20 * reliability          (smoothed: (completed + 2) / (completed + no_shows + no_responses + 4), last 90 days)
      + 10 * response_speed       (1.0 if avg response <= 3 min, down to 0 at 10 min; 0.5 if unknown)
      + 10 * experience           (min(years, 10) / 10)
      + newcomer_boost            (+5 if jobs_completed < 3, so new workers get seen)
```

- Return the ranking reason (admin only) so you can explain results.
- Sort by score desc, then `updated_at` desc, then UUID. Clamp score to 100. Cursor-paginate using all sort keys.
- Search endpoint filters: trade, district, block, pincode, min honour, available only.
- **Match blast on job post:** pick the top 5 eligible workers by the score above (tiers in order), send notifications, and write `match_blasts`. Never message the same worker twice for one job. Respect a daily per-worker cap (default 5 blasts/day).
