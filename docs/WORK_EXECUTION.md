# Prompt 15 — per-day work execution

Binding rules: `docs/guide/PART_M_v3_contracts.md` (M4/M5, superseding legacy),
`docs/guide/PART_E_state_machines_rules.md` (E4), `docs/guide/PART_G_api.md` (G6)
and `docs/prompts/PROMPT_15.md`. Decisions: D-15-01..D-15-08 in
`docs/DECISIONS.md`.

## Module layout (`app/modules/work/`)

| File | Responsibility |
| --- | --- |
| `bootstrap.py` | Idempotent per-day `work_days` insertion on assignment, called at acceptance (RECORD_ONLY) and at ESCROW funding completion. Rows are reused, never recreated. |
| `state.py` | Pure policy: arrival/finish windows (shift −60m), snapshot-fed no-show cutoff/reminder, `due_paise`, haversine (half-up metres, transient), terminal-state set. |
| `repository.py` | Canonical peek-then-lock chains (job → assignment → work unit → proposal/finish request) and live actor-role locking. |
| `schemas.py` | Allowlisted request bodies. Coordinates exist only as transient arrival input. |
| `lifecycle.py` | Every durable transition: timers, arrival, finish (ordinary + mutual early finish), proposals, approval/settlement initiation, absent/no-show, decision handling, PAID hooks, job-completion cascade. Shared by HTTP and scheduler paths. |
| `reconcile.py` | Internal operator command: batched, idempotent sweep that schedules only missing applicable activation timers for existing bookings (dry-run capable; past-due/wrong/terminal timers become review-required, never rewritten). |
| `service.py` | HTTP-facing operations: party checks, live role recheck under lock, restricted wage access for suspended workers (account-level check only). |
| `handlers.py` | The 12 Prompt 15 Mode A scheduler handlers. Business locks precede `ctx.fence()`; every handler revalidates live state and deadline. |
| `router.py` | Part G6 endpoints under `/api/v1`, idempotency-keyed POSTs, `no-store` responses. |

## Day state machine (E4)

`SCHEDULED → WORKER_ARRIVED → ARRIVAL_CONFIRMED → WORK_FINISHED →
APPROVED | AUTO_APPROVED → PAID`, with `UNFUNDED` (rolling ESCROW arrival
before funding), `ABSENT`, `NO_SHOW`, `CANCELLED`, `DISPUTED` as the
non-happy states. `PAID` is reached **only** on provider confirmation
(ESCROW) or both-side external confirmation (RECORD_ONLY) — approval alone
never fabricates payment. Job (`BOOKED → IN_PROGRESS → COMPLETED`, plus
`REOPEN → OPEN`) and assignment (`booked → in_progress → completed`)
executable edges live in `jobs/state.py` / `requests/state.py`; cancellation
edges remain owned by Prompts 14/15 cancellation flows.

Job completion derives exactly once when every unit is terminal
(`PAID/ABSENT/NO_SHOW-resolved/CANCELLED`) and every PAID unit is settled.
A `DISPUTED` day blocks completion (Prompt 17 resolves it); an **unresolved
NO_SHOW** (no employer decision yet) also blocks it — see D-15-01. Honour
completed-work rewards (+5 worker / employer) apply only when at least one
day is actually PAID; employer on-time +3 only when funding, approval and
payment confirmation were all on time (silent review forfeits it).

## Timers (all registered `implemented`, Mode A)

| Action | Due | Effect |
| --- | --- | --- |
| `ARRIVAL_AUTO_CONFIRM` | arrival +30m | `ARRIVAL_CONFIRMED` by system; a workflow marker, not proof of presence |
| `NO_SHOW_REMINDER` | `min(start+reminder_after, cutoff−15m)`, future-only | reminds both parties if no arrival |
| `NO_SHOW_DECLARE` | `min(start+declare_after, end)` | verifies no-show, refunds day, worker −8 Honour, opens 24h decision timer; unfunded ESCROW days become `UNFUNDED` with no penalty |

`declare_after`/`reminder_after` are the immutable booking-policy snapshot
values (`no_show_declare_seconds`/`no_show_reminder_seconds`, defaults
14400/7200) — never live settings (D-15-07).
| `APPROVAL_REMINDER_12H` / `_22H` | finish +12h / +22h | reminds employer inside the 24h review window |
| `AUTO_APPROVE` | finish +24h | expires pending proposals, approves full uncontested wage, employer silent-review −1; blocked by open financial disputes |
| `WAGE_PROPOSAL_EXPIRE` | proposal deadline | expires unanswered proposal; never extends the 24h window |
| `WORK_FINISH_REMINDER` | shift end | support-side admin alert only; invents no finish |
| `WORK_COMPLETION_OVERDUE` | shift end +24h | flags `response_overdue`, support alert; invents no attendance |
| `NO_SHOW_DECISION_EXPIRE` | declaration +24h | auto-reopen (future-only) when no employer decision |
| `EXTERNAL_PAYMENT_REMINDER` | approval +24h | reminds both parties (RECORD_ONLY outstanding) |
| `EXTERNAL_PAYMENT_ESCALATE` | approval +72h | routes to support; silence never confirms payment |

Activation happens in `schedule_activation` at funding completion (ESCROW)
or booking acceptance (RECORD_ONLY). Hourly siblings remain Prompt 16.

## Attendance, no-show and decisions

- Arrival opens at `start − 60m`. The finish window opens at `end − 60m`:
  inside `[end − 60m, end)` the worker may **request** a mutual early finish
  (`POST /work-days/{id}/early-finish-requests`) and the employer may accept
  or reject it (`POST /early-finish-requests/{id}/accept|reject`). A request
  alone finishes nothing and starts no approval clock; silence never
  completes the day (no timer decides a request). Only an accepted mutual
  early finish starts the approval clock before the scheduled end. The
  ordinary unilateral finish tap is available at/after the scheduled end and
  supersedes any still-pending request in the same transition. One pending
  request per day at most (partial unique index), every step appends a
  `WorkDayEvent` and an audit row, and no wage reduction, unused-time refund
  or presence evidence is invented (D-15-06). Human support review of a
  contested early finish remains Prompt 17. Deadlines are rechecked on the
  request path, not only by timers.
- The no-show cutoff `min(start + declare_after, shift end)` and reminder
  `min(start + reminder_after, cutoff − 15m)` are one shared calculation
  (`honour/events.no_show_cutoff` / `no_show_reminder_at`, re-exported by
  work state) fed by the immutable booking-policy snapshot captured at offer
  time (`no_show_declare_seconds` / `no_show_reminder_seconds` alongside the
  financial terms), so the declaration timer, manual eligibility and the
  Honour evidence can never disagree and a later live-setting change can
  never reinterpret an accepted booking. Historical snapshots predating the
  fields resolve deterministically to the previously binding 4h/2h defaults
  without fabricated provenance (D-15-07).
- An employer early report before the cutoff is evidence only. A no-show is
  never declared after a recorded arrival.
- After declaration the employer chooses `reopen` or `cancel` within 24h
  (`POST /jobs/{id}/no-show/decision`); expiry auto-reopens. Either way the
  remaining unworked days of that assignment are cancelled, their
  reservations/tranches released/refunded, and including the no-show day's
  reservation slot. Reopen returns the listing to `OPEN` only when a
  cancelled day was still in the future; otherwise the assignment completes
  through the cascade. History is never rewritten. A reopened listing is
  relisted for the remaining dates only: `start_date`/`days_count` move to
  the first still-future date, the reopen refreshes the job's activity
  anchor, and the Prompt 10 `JOB_EXPIRE` obligation is re-armed for the new
  span (supersede-or-new-generation, D-15-04). A replacement worker is then
  solicited through the ordinary request service — the same worker can
  never be re-offered the listing, a live assignment still blocks
  solicitation, and the replacement booking derives fresh work-day,
  reservation and tranche identities for the remaining dates only.

## Existing-booking timer reconciliation

`app/modules/work/reconcile.py::reconcile_work_timers` is the internal
operator command for bookings whose activation timers are missing (for
example after scheduler loss). It sweeps pre-finish daily units on live
bookings in keyset batches (cursor-resumable, restart-safe, idempotent),
re-locking and revalidating each day under the canonical chain lock, and
schedules **only missing applicable** timers at their original
snapshot-derived deadlines (`NO_SHOW_REMINDER`, `NO_SHOW_DECLARE`,
`ARRIVAL_AUTO_CONFIRM`, `WORK_FINISH_REMINDER`, `WORK_COMPLETION_OVERDUE`).
Correct existing timers are left untouched; wrong-deadline or terminal
timers and past-due deadlines without trusted evidence are reported as
review-required and never rewritten or resurrected. `UNFUNDED` and
waiting-funding ESCROW days keep their restrictions. The report carries
per-day `inspected`/`skipped`/`review_required` (with day ids) and per-timer
`scheduled`/`unchanged` counts; `dry_run=True` computes the same plan and
writes nothing. Reconciliation never invents attendance, declares fault,
penalizes retroactively, manufactures confirmation, or initiates approval,
release or refund (D-15-08).

## Wage proposals, approval and bonus

- `reduce` proposals require worker acceptance; the accepted reduction
  applies the negative adjustment, releases the reduced amount and refunds
  the remainder. Amounts below the configured floor
  (`WAGE_FLOOR_PER_DAY_PAISE`, nullable) fail closed — with no authoritative
  floor configured, reductions are refused rather than guessed.
- `bonus` proposals record the adjustment on acceptance. An approval-time
  bonus is capped at `BONUS_CAP_PCT_OF_WAGE` of the day wage and funded
  through a distinct top-up tranche (`topup:bonus:{day_id}`) whose funding
  deadline runs from the approval instant (`funding_window_seconds` from the
  immutable terms snapshot, default 7200s). The base wage never waits for
  the optional bonus.
- Approval on ESCROW initiates release from the funded base tranche;
  provider confirmation flips the day to `PAID` (`settlement.sync_work_payment`
  → `on_unit_payment_settled`). The webhook path threads the worker's
  settings service through `OutboxPublisher → dispatcher.inbox →
  confirm_operation` so configured values apply there too (D-15-03).
- A bonus top-up funded after the base wage settled still captures and
  releases for an approved/paid day; the capture gate's completed-assignment
  exception is scoped to top-ups only (D-15-02).

## RECORD_ONLY

Approval establishes the external obligation (`DUE`), never payment
evidence. Partial confirmed declarations accumulate (`PARTIALLY_PAID`); full
confirmation mirrors to `SETTLED` and flips the day to `PAID` via
`on_external_settled`. Either party may declare: the employer declares
payment made and the worker confirms/contests it, or the worker reports
receipt independently (Part M M4) and the employer acknowledges/contests
that exact declaration — only the counterparty may respond, and an employer
acknowledgment of a worker report settles the same way. Silence confirms
nothing; contested or expired declarations freeze further declarations per
Prompt 13 rules. A cancelled assignment's approved worked days keep their
external obligation: late declaration/confirmation remains valid (the
eligibility due checks still fail closed for unapproved units).

## Location check (optional, default off)

With `LOCATION_CHECK_ENABLED`, arrive may carry coordinates. Only the
rounded distance (`distance_m`, whole metres) and `within_radius` against
`LOCATION_CHECK_RADIUS_M` are stored in `arrival_checks`; raw coordinates
are never persisted, and a missing/out-of-radius fix never blocks arrival.

## Notifications

Work events map in `notifications/service.py` to existing templates with
payloads of exactly `{"user_id"}` (plus `update_kind` for external-payment
updates, including the new `due` kind): `work.worker_arrived`,
`arrival_auto_confirmed` (both directions), `work.finished →
work_finished_review_started`, `approval_reminder`, `auto_approved →
work_auto_approved`, `work.no_show_reminder`, `work.no_show_declared`
(declared and decided), `wage_proposal_received/decided`,
`work.early_finish_requested/decided` (ask to the employer; decision to the
worker), `external_payment.due → external_payment_update`.

## Endpoints (Part G6)

`POST /work-days/{id}/arrive|confirm-arrival|finish|approve|mark-absent|report-no-show|wage-proposals|early-finish-requests`,
`POST /wage-proposals/{id}/accept|reject` (worker),
`POST /early-finish-requests/{id}/accept|reject` (employer),
`POST /jobs/{id}/no-show/decision` (employer), `GET /work-days/{id}`
(including the latest `early_finish_request` when one exists).
All POSTs are idempotency-keyed; parties are rechecked under lock and the
acting role is revalidated live (suspended roles lose new-work actions but
retain wage-proposal response access).

## Schema (migrations `0007_work_execution`, `0008_hourly_work_execution`)

Adds `work_days.no_show_declared_at`; nonnegative due/adjustment CHECKs;
partial unique indexes guaranteeing at most one pending wage proposal per
work day/unit; allowlist-protected nullable `jobs.site_latitude/site_longitude`
with pair and range CHECKs. The targeted corrections add the
`work_finish_requests` ledger (one mutual early-finish request per ask:
`PENDING → ACCEPTED | REJECTED | SUPERSEDED`, at most one pending per day via
partial unique index, composite FK to the work day, runtime grants
SELECT/INSERT/UPDATE with no DELETE). Migration `0008_hourly_work_execution`
adds the hourly provenance above — `clock_in_confirmed_by`,
`no_show_declared_at`, O3A `payable_minutes`, O7A `approved_additional_minutes`
with `worked_requires_clock_out` / `payable_within_worked` /
`approved_within_bounds` CHECKs, `hourly_session_events.evidence` (JSONB,
strict allowlist) and the `hourly_additional_work_authorizations` /
`hourly_attendance_corrections` ledgers (runtime SELECT/INSERT/UPDATE, never
DELETE) — 71 application tables in total. The append-only SELECT/INSERT-only
protection on `hourly_session_events` and `audit_log` is re-asserted and tested
with real `mokama_app` credentials. Both downgrades refuse while their facts
exist.

## Tests

- `tests/unit/test_work_state.py` — windows, cutoff identity with Honour,
  snapshot policy resolution (present/historical/corrupt), reminder cap,
  distance rounding, executable edges, terminal set.
- `tests/unit/test_payments_policy.py` — financial-terms snapshot
  validation, including historical snapshots without the no-show keys and
  refusal of corrupt present values.
- `tests/integration/test_work_daily.py` — time-travel service/handler
  flows on real PostgreSQL: multi-day happy path to PAID + exactly-once
  completion/Honour, auto-confirm timing, no-show reminder/declare/refund/
  −8/decision (+expiry, +single-day pending), snapshot-bound no-show timing
  end to end, auto-approve + silent-review, reduction floor/accept/reject/
  expire, bonus cap/top-up-after-PAID, RECORD_ONLY partial→full
  confirmation, UNFUNDED arrival block, dispute blocks, location
  distance-only storage, absent refund, reminder/overdue/escalation timers,
  mutual early finish (window, single-pending, reject/re-ask, accept starts
  the approval clock, silence never completes, supersede on normal finish,
  lapsed acceptance, party authorization), and timer reconciliation
  (missing→scheduled at original deadlines, dry-run, idempotent replay,
  past-due/wrong-run-at review-required, unfunded-day skip, cursor batches).
- `tests/integration/test_work_api.py` — real ASGI + tokens: arrive replay
  and role fast-fail, confirm, GET, finish, bonus proposal accept, approve;
  report-no-show evidence-only; mark-absent; decision cancel over HTTP;
  mutual early finish over HTTP (early tap refused, idempotent request,
  pending request on the day view, accept finishes the day).
- `tests/unit/test_hourly_state.py` — hourly policy: transition table, exact
  elapsed seconds, ROUND_HALF_UP minute rounding (D-16-A), O3A payable
  commencement/early-arrival split, O7A approval bounds, cumulative base /
  additional split without rounding drift (1 min = 167, 3 min = 500), the
  zero-rounded review predicate and the frozen accounting projection.
- `tests/integration/test_work_hourly_execution.py` — real-PostgreSQL matrix for
  the audit findings: D-1 immutable anchor + O2A event evidence, O3A early
  arrival, D-3 unfunded clock-in, D-2 ESCROW release/refund, D-5 accepted
  reduction applied once, D-6 over-approval refused, unilateral reduction
  refused, D-7 no-show refund/Honour/decision timer/notifications, D-8 reminder
  notifications + overdue escalation without inventing a clock-out, D-11 hourly
  audit entity type, D-12/D-13/D-14/D-15 proposal authorization, settings TTL,
  durable expiry writer, O1A typed floor failing closed, O6 additional-hours
  authorization/funding/release, unfunded overage preserved as an obligation,
  O4A append-only corrections, D-16 zero-rounded review, D-17 lock-free reads
  (proved while another transaction holds the row lock), RECORD_ONLY
  obligations without ESCROW rows, PAID only from confirmed settlement, D-10
  activation timers, the prompt-16 item 6 approval window driven through a real
  claim/fence/complete cycle, and the restricted `mokama_app` role exercising
  the whole path plus refused UPDATE/DELETE/TRUNCATE on the append-only
  ledgers.

- `tests/integration/test_work_hourly_cancellation_policy.py` — the D-16-O §3
  numeric matrix on a 4h/10 000-per-hour session (12 h + 1 s ⇒ 0, exactly 12 h ⇒
  10 000 with no Honour penalty, 12 h − 1 s ⇒ 10 000 + late penalty, trusted
  arrival ⇒ 20 000, 1 h ⇒ 20 000, 3 h ⇒ 30 000, 4 h ⇒ 40 000), plus
  additional-work principal protection, existing-payout non-duplication, replay
  refusal, unresolved clock-out evidence, RECORD_ONLY obligation/declaration and
  unchanged worker-cancellation protections.
- `tests/integration/test_work_hourly_handlers.py` — the hourly timer handlers
  reached directly (no-show reminder and system declaration with their
  `deadline_not_reached`/`state_moved_on`/`arrival_recorded` guards, hourly
  approval reminder, hourly proposal expiry, both clock-out timer deadlines, the
  24h hourly no-show decision expiry resolving once without a second refund) and
  the stale-claim fence aborting an `AUTO_APPROVE` handler with no state change,
  no notification and no payment operation.
- `tests/integration/test_work_hourly_concurrency.py` — six hourly races on
  independent PostgreSQL transactions: manual vs auto approval, clock-out vs
  cancellation, settlement confirmation, employer vs employer cancellation,
  worker vs employer cancellation and approval vs cancellation. Daily
  concurrency tests are never presented as hourly lifecycle evidence.

## Hourly execution (Prompt 16)

The hourly machine lives in `app/modules/work/hourly.py` (pure policy) and
`app/modules/work/hourly_lifecycle.py` (durable transitions). It reuses the
Prompt 15 bootstrap-created `HourlySession`, the `hourly_session_events`
append-only ledger, `ArrivalCheck`, `WageProposal`, the canonical row-lock order
(`job → assignment → hourly_session → proposal`), the Prompt 14 settlement verbs
and the Prompt 09 scheduler. No second state machine, engine or table family was
introduced.

### Quantities that stay separately identifiable (§4)

| Quantity | Where | Meaning |
| --- | --- | --- |
| `recorded_seconds` | derived | exact clock-in → clock-out duration (Decimal) |
| `early_arrival_seconds` | derived | presence before the scheduled start: preserved evidence, not auto-paid (O3A) |
| `worked_minutes` | `hourly_sessions.worked_minutes` | ROUND_HALF_UP attendance minutes (D-16-A) |
| `payable_minutes` | `hourly_sessions.payable_minutes` | O3A ordinary payable minutes: `max(scheduled_start, clock_in) → clock_out` |
| `max_minutes` / `computed_amount_paise` | bootstrap | contracted capacity and the **immutable funding anchor** (D-1) |
| `approved_minutes` | `hourly_sessions.approved_minutes` | approved **base** minutes, `0 ≤ x ≤ min(worked, contracted_max)` (O7A) |
| `approved_additional_minutes` | `hourly_sessions.approved_additional_minutes` | additional legitimate minutes, only when a funded occurrence covers them (O6/O7A) |
| `outstanding_overage_minutes` | projection | payable minutes neither approved nor funded: a preserved obligation, never truncated |
| `wage_adjustment_paise` | `hourly_sessions.wage_adjustment_paise` | accepted bonus money only; a minute-reduction is **never** also deducted here (D-5) |
| `final_amount_paise` | approval | earned total actually owed |

Money is integer paise: `hourly_amount(rate, minutes)` rounds HALF_UP once, and
base/additional splits use cumulative differences so `base + additional` always
equals the same total (1 min = 167 paise, 3 min = 500 paise, never 501).

### Transitions

`on-the-way → clock-in → (employer/system confirm) → clock-out → approve →
PAID`, with `NO_SHOW`, `DISPUTED` and `CANCELLED` as specified by E5.
`clock_in` refuses an unfunded ESCROW session (D-3: `accepted_awaiting_funding`
is never permission to work). Approval bounds are enforced against the persisted
record, not the request: over-approval is refused (D-6) and a reduction requires
an accepted proposal (no unilateral reduction). `PAID` is written only by the
provider/external confirmation hooks (`on_hourly_settled`,
`on_hourly_external_settled`), never by approval.

### Settlement

* ESCROW approval releases `hourly_amount(rate, approved_base)` from the base
  tranche (refunding the unearned remainder) and releases each approved
  additional occurrence from **its own** funded top-up, with the stable reason
  `work-hourly-overage:{session_id}:{authorization_id}` so a replay or a late
  capture cannot duplicate a release.
* Bonus money is funded through `topup:bonus:{session_id}`; additional hours use
  `topup:overage:{session_id}:{authorization_id}` (a static per-session key would
  let a second increment reuse the first tranche).
* RECORD_ONLY approval creates the `external_payment_records` obligation (no
  ESCROW call), arms the 24h reminder and 72h escalation, and notifies both
  parties; the hourly PAID callback runs from the counterparty-confirmed receipt.
* A zero-earned RECORD_ONLY session settles to `PAID` through the same
  zero-due path as Prompt 15.

### Employer cancellation (D-16-O)

The single settlement loop in `payments/cancellation.py` implements the
owner-approved hourly guarantee. The reference value is the immutable original
contracted base session amount (`computed_amount_paise` = accepted rate ×
contracted minutes, `ROUND_HALF_UP`), never bonuses or additional-hour top-ups.

| Cancelled by the employer | Worker receives | Honour |
| --- | --- | --- |
| > 12 h before start | 0 (full refund) | none |
| exactly 12 h before start | 25 % (10 000 of 40 000) | none |
| < 12 h before start | 25 % | existing late-cancel rule |
| after trusted arrival | `max(earned, 50 %)` | existing rules |
| 1 h earned of 4 h | 20 000 (10 000 earned + 10 000 guarantee) | — |
| 3 h earned of 4 h | 30 000, refund 10 000 | — |
| 4 h earned of 4 h | 40 000, refund 0 | — |

Rules enforced by the engine: never more than captured-and-available capacity,
never a re-payment of an already released amount, never a refund of earned wages,
never a carve from an additional-work tranche, and never a fabricated minute.
`ON_THE_WAY` is not a trusted arrival.

When attendance is unresolved (clocked in, not clocked out) D-16-J still holds
the principal, because an immediate percentage refund could destroy a larger
earned wage; the applicable guarantee is recorded as append-only evidence
(`employer_cancel_compensation_hold`) for review and the session settles through
its later clock-out. Worker cancellations are unchanged.

RECORD_ONLY applies the same numbers as an authorized
`external_payment_records` obligation (session marked `DUE`, both parties
notified, zero ESCROW operations, no claim that money moved); the declaration
path accepts it only when the append-only evidence authorizes exactly that
amount.

**External launch dependencies.** Production wage-policy review (labour-law and
tax treatment of percentage cancellation compensation, including its interaction
with statutory notice pay) and regulatory review must complete before ESCROW is
enabled live; see D-16-O.

Regression evidence: `tests/integration/test_work_hourly_cancellation_policy.py`
(boundary, arrival, earned-vs-guarantee, on-the-way, unresolved clock-out,
partial payout, additional-work principal, replay, RECORD_ONLY, worker cancel).

### Absence, review and support

`declare_no_show` (employer or the system timer) refunds the captured base
principal, records `worker_no_show`, arms `NO_SHOW_DECISION_EXPIRE` and notifies
both parties (D-7). A missing clock-out is never invented: `SESSION_REMINDER`
notifies the worker and employer (D-8) and `HOURLY_CLOCK_OUT_OVERDUE` flags
`response_overdue` for support. A materially positive session that rounds to
zero minutes is routed to support review instead of being paid or forfeited
silently (D-16). Worker-reported clock corrections are append-only
`hourly_attendance_corrections` rows that never rewrite the authoritative
timestamp (O4A); contested adjudication is Prompt 17.

### Endpoints (hourly)

`POST /work/sessions/{id}/on-the-way|clock-in|confirm-clock-in|clock-out|approve`,
`POST /work/sessions/{id}/wage-proposals`,
`POST /work/sessions/{id}/additional-work` (employer authorization),
`POST /work/sessions/{id}/attendance-corrections` (worker report),
`GET /work/sessions/{id}`.
`POST /work/wage-proposals/{id}/accept|reject` is a **single** proposal namespace
for both unit kinds; the lifecycle resolves the kind from the persisted proposal
(D-13), so an hourly proposal is never reported as `not found`. All POSTs are
idempotency-keyed, parties are rechecked under lock, and the acting role is
revalidated live (D-12). The GET never takes `FOR UPDATE` (D-17).

### Acceptance-gate corrections (2026-12-27)

The final targeted gate added executed evidence and fixed three demonstrated
defects inside the hourly slice. Decisions D-16-I … D-16-N record the reasoning.

* **Bonus money has one writer** (D-16-K). Accepting a `bonus` proposal records the
  decision; `approve` adds the accepted total to `wage_adjustment_paise` once.
  Before the fix, acceptance *and* approval each added it (55 000 paid for a
  50 000 obligation).
* **Cancellation then approval converges** (D-16-L). A cancellation after
  clock-out settles the earned minutes and refunds the remainder; the later
  approval records that outcome from what is already released instead of raising
  `capture_capacity_exceeded`. The session reaches `APPROVED` with
  `payment_state = "SETTLED"` and no second release, so the record is truthful
  and `AUTO_APPROVE` stops retrying.
* **Hourly reads hide existence** (D-16-N). `GET /work/sessions/{id}` answers
  `404` to a non-party, matching the daily read; write paths keep their explicit
  `403` role denials (D-12).
* **The hourly no-show reminder is armed** (D-16-M), so the documented "start + 2h
  remind both" timer is reachable for hourly units too (§7 inventory).

Executed evidence added by the gate: `test_work_hourly_api.py` (real ASGI routes
with real tokens: lifecycle, replay and conflicting idempotency, role and
ownership denial, suspension, proposal authorization and accepted-reduction
approval, additional-work authorization, attendance correction, confidentiality),
`test_work_hourly_record_only.py` (RECORD_ONLY end to end, split into a settled
scenario, a reminder/escalation-then-settlement scenario, an unanswered-declaration
expiry scenario and a contested scenario), `test_work_hourly_concurrency.py`
(approval vs auto-approval, clock-out vs cancellation, duplicate settlement
confirmation on independent PostgreSQL connections), plus
`test_contested_additional_work_holds_settlement_and_conserves_the_ledger`,
`test_approval_after_cancellation_records_the_wage_without_repaying` and
`test_hourly_timer_inventory_matches_the_documented_contract`.

### Runtime privileges (§3)

`mokama_app` holds `SELECT`/`INSERT` on `hourly_session_events` and `audit_log`,
`SELECT`/`INSERT` plus a **column-level** `UPDATE` only on the transition columns
(`hourly_sessions`: `status, tranche_id, updated_at`; `wage_proposals`:
`status, resolved_at, updated_at`), and no `DELETE`/`TRUNCATE`. Denied operations
raise SQLSTATE `42501`. Append-only hourly ledgers stay append-only at runtime
while the lifecycle columns remain writable.

## Prompt 17 — dispute freeze and restoration

A financial dispute moves its unit to `DISPUTED` (daily and hourly alike),
freezes the unit's uncommitted tranches and cancels the pending
`AUTO_APPROVE`/approval reminders; disputed units block
approval/auto-approval/completion without affecting unrelated units.
Adjudication restores the unit to its exact pre-dispute status (the frozen
`pre_dispute_state`) and re-arms the approval timers from the original
finish/clock-out anchors — no fresh approval window is granted (D-17-G).
`payment_settled_at` is stamped only on authoritative settlement (provider
confirmation or RECORD_ONLY counterparty confirmation), which also anchors
the 72 h post-settlement complaint window.

## Boundaries still owned later

Real provider execution (Prompt 21). Human support adjudication of contested
attendance corrections, claimed no-shows and overage obligations runs through
the Prompt 17 dispute surface (queue, assign, decide); the AI summary is a
Prompt 19 extension point and is deliberately not implemented.
