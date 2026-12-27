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

## Schema (migration `0007_work_execution`)

Adds `work_days.no_show_declared_at`; nonnegative due/adjustment CHECKs;
partial unique indexes guaranteeing at most one pending wage proposal per
work day/unit; allowlist-protected nullable `jobs.site_latitude/site_longitude`
with pair and range CHECKs. The targeted corrections add the
`work_finish_requests` ledger (one mutual early-finish request per ask:
`PENDING → ACCEPTED | REJECTED | SUPERSEDED`, at most one pending per day via
partial unique index, composite FK to the work day, runtime grants
SELECT/INSERT/UPDATE with no DELETE) — 69 application tables in total.
Downgrade refuses while Prompt 15 facts exist (including finish requests).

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

## Boundaries still owned later

Hourly execution (Prompt 16, including hourly timers and session proposals),
dispute resolution that unfreezes `DISPUTED` days and human support review
of contested early finishes (Prompt 17), real provider execution
(Prompt 21). Disputed days block approval/auto-approval/completion
here without freezing unrelated days.
