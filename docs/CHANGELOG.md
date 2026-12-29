# Changelog

## Prompt 18 — Admin console APIs + corrective gate (2026-12-28)

Migrations `0010_admin_ops` + `0011_safety_report_urgency` (0011 sole head,
72 tables, no new tables): explicit `risk_flags.escalated` status,
`auth_sessions.restricted` marker, `reconciliation_items` disposition lifecycle
columns, persisted `user_reports.urgent`; guarded downgrades. Final closure
(D-18-I) also narrows `mokama_app` on risk_flags/reconciliation_items to exact
column-scoped grants inside unmerged 0010 (no table INSERT/UPDATE, no DELETE).

- **Console surfaces** — RBAC-extended dashboard (shared-Redis 45 s role-isolated
  cache), user moderation with session revocation and closure-blocker inventory,
  job force-close (`policy`/`refund_all`; protected-entitlement refusal with
  structured breakdown; positive-exposure super_admin maker-checker), risk queue
  with persisted escalation, payments console, read-mostly settings editor, audit
  viewer and gated CSV export (recent TOTP + reason + bounded all-or-nothing),
  data-requests queue, safety blocks/reports with OD-8 restricted sessions, and a
  consolidated permission-filtered support queue.
- **Honour** — appeal timers honour `HONOUR_APPEAL_SLA_SECONDS`; historical timer
  reconciliation command (D-15-08 pattern: cursor, dry-run, review-required).
- **Safety (restored E-14, D-18-I)** — closed category catalogue with
  server-derived persisted urgency (`unsafe_workplace`/`violence` always urgent,
  `harassment` urgent only on immediate danger, no client downgrade), evidence
  note ≤2000 chars, 10/account/Asia-Kolkata-day ordinary quota enforced
  transactionally (429 with retry details; urgent bypass never discards), HTTP
  idempotency, reporter masking outside `USERS_MODERATE`. Fresh blocks terminate
  still-PENDING requests through the Prompt 12 machinery in the same transaction.
- **Suspended read-back** — restricted sessions read a positive 24-type
  allowlisted notification projection (wages/payments/disputes/honour/security
  outcomes); solicitation and future types stay invisible; `Current` unchanged.
- **§14** — phone-suffix search is exactly four digits, per-admin rate-limited
  (30/60 s fail-closed), audited without the suffix, access logging off;
  data-requests are super_admin-only with start-processing as the only transition.
- **Evidence** — final closure gate 992 integration / 626 unit / 1,618 passed
  (all 1,602 prior outcomes preserved; coverage ≥85% floor, exact figure in gate
  evidence); real-`mokama_app` runtime-grant suite incl. column-denial cases;
  fresh-rebuild migration proof (single head 0011, 72 tables, `alembic check`
  clean, exact privilege matrix) and guarded-downgrade refusal on scratch.

## Prompt 17 — Disputes and adjudication (2026-12-28)

Migration `0009_dispute_adjudication` (sole head, 72 ORM tables): decision and
fault provenance columns with coherence CHECKs on `disputes`, append-only
`dispute_allocations`, `payment_settled_at` on work days/hourly sessions,
`external_payment_records.waived_paise` (totals equality preserved),
immutability triggers, narrowed runtime grants, guarded downgrade.

- **Raise/freeze** — financial disputes freeze uncommitted tranches, move the
  unit to `DISPUTED` and cancel `AUTO_APPROVE`; fully committed or settled
  units are contested via complaints inside the 72 h post-settlement window.
  Concurrent raises by both parties produce exactly one dispute.
- **Adjudication** — protected earned floor first (never split), unit-level
  HALF_UP rounding, sequential multi-tranche fill, explicit fault with
  fault-only Honour, intent-hash decision idempotency, maker-checker at the
  manual-release threshold, conflict-of-interest exclusion (party or linked
  admin). ESCROW executes via dispute-authorized reserves; RECORD_ONLY
  waivers move balance to `waived_paise` and record the outstanding obligation.
- **Timers & access** — response-due/SLA 24/48/72 h and the daily overdue
  digest implemented in the scheduler; silence alerts but never decides.
  Suspended accounts get a confined dispute surface; support is masked and
  denied evidence (60-second audited URLs for parties/moderators+).
- **Evidence** — 45 new tests across service, admin/timer and pure-policy
  suites, plus the Prompt 16 hourly mandatory-outbox rollback proof.

## Prompt 16 final policy alignment — hourly cancellation guarantee (2026-12-27)

Owner-approved policy D-16-O replaces the undefined hourly compensation basis of
D-16-J (the hold itself is kept).

- **Employer-cancellation guarantee (D-16-O)** — one engine
  (`payments/cancellation.py`) now protects `max(earned_base_wage, guarantee)` for
  an employer-cancelled hourly session, using the frozen booking percentages and
  the immutable original contracted base session value
  (`computed_amount_paise`) as reference: nothing beyond 12 h before the start,
  25 % exactly at 12 h *without* the late-cancellation Honour penalty, 25 % plus
  the existing penalty inside 12 h, 50 % after a trusted arrival. The guarantee is
  carved only from the session's own base principal, never from an
  additional-hour tranche, never beyond captured-and-available capacity, and never
  re-pays an amount an earlier settlement already released. Earned wages are
  never refunded or reduced; worker cancellations are unchanged; `ON_THE_WAY` is
  not a trusted arrival.
- **Unresolved attendance still holds (D-16-J, amended)** — a clocked-in session
  without a clock-out keeps its principal and records the applicable guarantee as
  append-only `hourly_session_events` evidence
  (`employer_cancel_compensation_hold`, one row per held tranche) instead of
  issuing an irreversible percentage refund that could destroy a larger earned
  wage.
- **RECORD_ONLY obligations** — the same numbers become an authorized
  `external_payment_records` obligation (session `DUE`, both parties notified,
  zero ESCROW operations, no claim that money moved). `declare_external_payment`
  accepts that amount only when the append-only evidence authorizes it and the
  record matches it exactly; a later approval accepts the wage/obligation
  mismatch only against the same evidence.
- **Evidence** — `tests/integration/test_work_hourly_cancellation_policy.py`
  implements the seven-row §3 matrix (12 h + 1 s, exactly 12 h, 12 h − 1 s,
  trusted arrival, 1 h / 3 h / 4 h earned) plus additional-work principal
  protection, existing-payout non-duplication, replay, unresolved clock-out
  preservation, RECORD_ONLY obligations/declaration and worker cancellation;
  `tests/integration/test_work_hourly_handlers.py` adds focused hourly handler and
  stale-claim fence coverage (§4), and `test_work_hourly_concurrency.py` now runs
  six hourly races on independent PostgreSQL transactions (employer vs employer
  and worker vs employer cancellation and approval vs cancellation join the three
  original cases), so every hourly monetary path has direct concurrency evidence.
- **Evidence-gap closure** — the hourly branch of the 24h employer no-show
  decision window (`resolve_no_show_decision`) had no executed evidence; it now
  has one focused regression asserting the window is enforced, the resolution is
  recorded exactly once with `replacement_shift_created = false`, and the
  declaration's principal refund is never repeated. No application code changed.
- **External launch dependency** — production wage-policy review (labour-law and
  tax treatment of percentage cancellation compensation) and regulatory review
  are recorded as blocking ESCROW go-live, not code-completable.


## Prompt 16 acceptance gate — executed evidence and four corrections (2026-12-27)

The final targeted gate re-used the delivered evidence, reproduced the two
outstanding risks and fixed the defects it demonstrated. Decisions D-16-I..D-16-N.

- **§2 daily self-cancel reproduced and fixed (D-16-I)** — a real scheduler-claimed
  `AUTO_APPROVE` completed by `approve_day` hit
  `ck_scheduled_actions_cancelled_state_coherent`; the shared scheduler call now
  completes the executing row and work timers cancel with `skip=`. Daily suite 47
  passed; hourly behaviour unchanged.
- **§5 double bonus payment fixed (D-16-K)** — acceptance no longer writes money;
  `approve` is the single writer of `wage_adjustment_paise`. A 240 + 30 minute
  session with a 5 000 bonus now settles 50 000, releasing the bonus tranche and
  the overage tranche once each.
- **§8 approval after cancellation fixed (D-16-L)** — approval following a
  post-clock-out cancellation previously raised `capture_capacity_exceeded` and
  left the session `CLOCKED_OUT` with money already paid. It now records the
  approval from the released capacity (`SETTLED`, no second release).
- **§7 confidentiality fixed (D-16-N)** — `GET /sessions/{id}` answers `404` to a
  non-party instead of disclosing existence with `403`.
- **§7 inventory fixed (D-16-M)** — `NO_SHOW_REMINDER` is now armed for hourly
  sessions, matching `docs/SCHEDULER.md` §16.
- **New executed evidence** — `test_work_hourly_api.py` (3 ASGI tests),
  `test_work_hourly_record_only.py` (4 RECORD_ONLY end-to-end scenarios),
  `test_work_hourly_concurrency.py` (3 independent-transaction races), plus
  §5 contested-obligation/ledger-conservation, cancellation-then-approval and
  timer-inventory tests in `test_work_hourly_execution.py`.
- **§3 privileges** — the runtime role's column-level `UPDATE` grants and the
  `42501` denials are recorded in `docs/WORK_EXECUTION.md` (append-only ledgers,
  no `DELETE`/`TRUNCATE`).

## Prompt 16 — hourly work execution: audit corrections and completion (2026-12-27)

PR #20 review found 18 defects (D-1…D-18) in the hourly slice; this entry records
the corrections. Decisions D-16-A..D-16-H. The legacy Prompt 16 instructions and
the binding V3 contracts (Part M) are unchanged.

- **Money never rewrites its own anchor (D-1)** — `computed_amount_paise` stays
  the immutable funding anchor; clock-out records `clock_out_at`,
  `worked_minutes` (ROUND_HALF_UP) and O3A `payable_minutes`.
- **Approval settles (D-2/D-4)** — ESCROW is released from the anchor and each
  funded additional occurrence (`work-hourly-overage:{session}:{authorization}`),
  unearned remainder refunded, bonuses funded through `topup:bonus:{session}`;
  RECORD_ONLY creates the obligation and arms 24h/72h timers. `PAID` only from
  provider/counterparty confirmation.
- **Funded work only (D-3)** — an ESCROW session cannot clock in before its base
  principal is funded.
- **No double deduction (D-5), no over-approval (D-6), O7A bounds** — an accepted
  reduction sets the approved-minute ceiling once; approval can never exceed
  `min(payable, contracted_max)`; additional minutes are separately identified and
  only payable when funded, with the rest preserved as an outstanding obligation.
- **No-show and missing clock-out (D-7/D-8)** — principal refund, `worker_no_show`,
  decision timer and both notifications; the clock-out reminder is a durable
  localized notification.
- **Scheduler reachable (D-10, O5′)** — `schedule_activation` arms the hourly
  no-show reminder/declare, `SESSION_REMINDER` (the only clock-out reminder; the
  `HOURLY_CLOCK_OUT_REMINDER` alias stays non-executable) and the 24h overdue
  escalation; clock-out arms the 12h/22h reminders and auto-approval.
- **Audit identity (D-11), authorization (D-12/D-13), TTL (D-14), expiry writer
  (D-15), zero-rounded review (D-16), lock-free reads (D-17), one constant per
  policy value (D-18).**
- **O2A/O1A** — strict allowlisted `hourly_session_events.evidence`; a typed
  `WAGE_FLOOR_PER_HOUR_PAISE` that is never derived from the daily floor, fails
  closed only for reductions and never blocks a full-wage approval.
- **O4A/O6/O8A** — append-only worker attendance corrections, durable
  occurrence-specific additional-hours authorizations, and minimal localized
  notifications (`clock_out_reminder` in en/hi/or).
- Migration `0008_hourly_work_execution` (amended in place, 71 tables): the two
  new ledgers, the hourly provenance columns/CHECKs and the JSONB evidence column;
  guarded downgrade; append-only runtime protections re-asserted and tested with
  real `mokama_app` credentials.

## Prompt 15 targeted corrections — mutual early finish, snapshot no-show policy, timer reconciliation (2026-12-27)

Owner-directed corrections after the Prompt 15 acceptance review (PR #19);
same branch, no scope beyond daily execution. Decisions D-15-06..D-15-08.

- Mutual early finish (D-15-06): inside `[end − 60m, end)` the worker
  requests and the employer accepts/rejects
  (`POST /work-days/{id}/early-finish-requests`,
  `POST /early-finish-requests/{id}/accept|reject`); only acceptance starts
  the approval clock before the scheduled end, silence never completes the
  day, and the ordinary finish tap at/after the scheduled end supersedes a
  pending request. New `work_finish_requests` ledger in migration
  `0007_work_execution` (69 tables total). Support-review early finish
  remains Prompt 17.
- No-show timing (D-15-07): cutoff/reminder resolve from the immutable
  booking-policy snapshot (`no_show_declare_seconds`/
  `no_show_reminder_seconds` in the financial terms) through one shared
  calculation across HTTP, scheduler materialization/handlers and Honour;
  historical snapshots default deterministically to 4h/2h. Live settings no
  longer move accepted bookings.
- Timer reconciliation (D-15-08): internal batched operator command
  (`app/modules/work/reconcile.py`) schedules only missing applicable
  activation timers at original snapshot deadlines for existing bookings;
  past-due/wrong/terminal timers are review-required, never rewritten;
  dry-run supported; `UNFUNDED`/waiting-funding restrictions preserved.

## Prompt 15 — per-day work execution (2026-12-27)

- New `app/modules/work/` module: shared lifecycle state machine for all E4 day states, HTTP service, Part G6 router, and the 12 Prompt 15 Mode A scheduler handlers. Prompt 12 work rows are reused via the existing idempotent bootstrap; nothing is recreated.
- Migration `0007_work_execution`: `work_days.no_show_declared_at`, nonnegative due/adjustment CHECKs, one-pending-wage-proposal partial unique indexes, and allowlist-protected nullable job site coordinates with pair/range CHECKs. Downgrade refuses while Prompt 15 facts exist. The targeted corrections above add the `work_finish_requests` table (69 application tables).
- Timers activated: arrival auto-confirm (+30m), no-show reminder/declare (shared cutoff `min(start+declare_after, end)` from the booking snapshot, default 4h; see D-15-07), approval reminders (12h/22h), auto-approve (+24h, dispute-blocked), wage-proposal expiry, finish reminder and completion-overdue support alerts, no-show decision expiry (future-only reopen), and external-payment reminder/escalation (+24h/+72h). Hourly siblings remain Prompt 16.
- Wages: reductions require accepted proposals and fail closed without an authoritative floor; bonuses are capped and funded through a distinct top-up tranche that never blocks the base wage; PAID is set only on provider confirmation (ESCROW) or both-side external confirmation (RECORD_ONLY). Job/assignment completion derives exactly once, with Honour only for actually paid work; disputed and unresolved-no-show days block completion (D-15-01).
- Bonus top-ups funded after base settlement still capture and release: the capture gate's completed-assignment exception is scoped to approved/paid-day top-ups under their own deadlines (D-15-02). Webhook-driven settlement now threads the settings service through the outbox publisher so configured Honour/policy values apply on that path (D-15-03).
- Optional location check stores only rounded distance and within-radius; raw coordinates are never persisted and never block arrival.
- Tests: `tests/unit/test_work_state.py` (9), `tests/integration/test_work_daily.py` (19), `tests/integration/test_work_api.py` (3), plus migration-head updates in the migration suites.

## Prompt 14 — ESCROW lifecycle (2026-12-24)

- Forward migration `0006_escrow_lifecycle`: base-tranche/occurrence uniqueness, phase-scoped ledger groups, fenced payment inbox and append-only provider attempts.
- Mock-only ESCROW checkout, capture, operation-level release/refund, late-capture refund, E9 cancellation, top-up and hold/rolling/stuck timers; all provider I/O is outside database transactions.
- P1/P2/P3/P4/P5 ledger postings, conservative capacity for UNKNOWN operations, durable retry identities, daily reconciliation and super-admin financial alerts/maker-checker controls; signed gateway fees stay separate from immutable tranche terms and wage capacity.
- Work/dispute settlement state follows confirmed operations only; compensation is carved from the base capture, and mock crash/outage recovery reuses the same operation key after provider status lookup.
- P2 allocation and P3 payout are independently evidenced; funding/order expiry, stuck admin retry and reconciliation mismatch scenarios are covered with PostgreSQL and the mock provider. Financial admin writes reauthorize the exact session and recent TOTP inside the mutation transaction; E9 post-arrival compensation requires trusted arrival evidence, not a platform auto-confirm marker.
- Funding/order/booking deadlines are enforced at capture processing as well as at provider occurrence time; a late capture cannot revive an expired window. The 24-hour rolling cancellation also derives an unresolved cutoff if its earlier timer did not run; both paths preserve one Honour event for the missed obligation.
- E9 cancellation compensation includes exactly 12 hours before start; employer Honour remains strictly under 12 hours. Boundary regressions confirm 12h±1s, confirmed principal conservation and protection of prior earned wages.
- Work/dispute integration points remain explicitly owned by Prompts 15–17; no live provider or fee policy is enabled.

## Prompt 12 — requests and booking (2026-12-12)

Five binding endpoints, offered-terms provenance, a RECORD_ONLY confirmed booking
and a real `REQUEST_EXPIRE` handler. Built only from existing infrastructure:
`JobService`/`authorize_employer`, the Prompt 10 job state machine, the Prompt 11
worker chain and eligibility rules, the Prompt 08 Honour authority, the Prompt 07
notification catalogue + transactional outbox, the Prompt 09 scheduler, Prompt 01
idempotency and `CursorCodec`, and the existing `UnitOfWork`/`Clock`.

### API (exactly five, under `/api/v1`)

| Method | Path | Role |
| --- | --- | --- |
| POST | `/jobs/{job_id}/requests` | employer |
| POST | `/jobs/{job_id}/requests/{request_id}/withdraw` | employer |
| POST | `/requests/{request_id}/accept` | worker |
| POST | `/requests/{request_id}/reject` | worker |
| GET | `/me/requests` | worker (incoming) / employer (outgoing) |

Mutations run inside the Prompt 01 idempotency context (replay-safe, fingerprinted
per route + body); the listing uses `SORT_CREATED_DESC` keyset paging.

### Schema — migration `20261212_f1c8d3a65b92` (+3 columns, +4 checks, +1 index)

- `job_requests.offer_snapshot` (JSONB), `payment_mode` (16), `offer_version`
  (int), all nullable so existing rows survive.
- Checks: `offer_snapshot_object`, `payment_mode_valid` (ESCROW/RECORD_ONLY
  only), `offer_version_positive`, `offer_provenance_complete` (the three move
  together — a half-recorded contract cannot exist).
- Index: partial `ix_job_requests_worker_responded_at` for answered-only
  statistics.
- Downgrade refuses when any request is `ACCEPTED` or carries an offer snapshot.
- 67 application tables, single head `f1c8d3a65b92`, `alembic check` clean.

### Behaviour

- **Deadline** `min(sent_at + REQUEST_TTL_SECONDS, first_shift_start)`; at
  `now == expires_at` acceptance is already invalid. A late scheduler never
  extends validity; an early one leaves the request `PENDING`.
- **Offered payment mode is captured at creation and disclosed** — never
  re-derived at acceptance (D-12-01, D-12-05). `MOCK` is never offered.
- **RECORD_ONLY acceptance** atomically creates the immutable assignment
  snapshot, the GiST-protected reservations (one per shift, half-open `[)`), the
  `REQUEST_PENDING → BOOKED` job transition, cancels the expiry, recomputes
  answered statistics, grants fast-accept Honour inside the existing window, and
  enqueues `request.accepted`.
- **ESCROW acceptance fails closed** with `owner_prompt: "14"`: no assignment, no
  reservation, no job transition, no Honour, no outbox row.
- **Reject/withdraw/expire** leave Honour untouched; withdrawal and expiry are
  never counted as worker responses (D-12-06).
- **Blocking** refuses a new solicitation and blocks acceptance.
- **Contact disclosure** only at `booked`/`in_progress`; before that the
  `contact_phone` key is *absent*, not blank.
- **Job cancel** in `REQUEST_PENDING` withdraws the pending request and cancels
  its expiry in the same transaction.
- **`REQUEST_EXPIRE`** is registered (TRANSACTIONAL, generation 1, deadline =
  the request's own `expires_at`); business locks precede the fence and every
  due action is revalidated live (D-12-08).

### Notifications

Six new types end to end (catalogue `REQUIRED_TYPES`, `EVENT_NOTIFICATION_TYPES`,
`EVENT_FIELDS`, en/hi/or): `request_received`, `request_accepted`,
`request_rejected`, `request_expired`, `request_withdrawn`, `job_reopened`.
50 total template types, 44 required (D-12-12).

### Scheduler manifest corrections (owner attribution)

- `DISPUTE_DUE_REMINDER` → owner `17` (was 14).
- `REVIEW_EXPIRE` → owner `05/06` (was 14).
- `BOOKING_EXPIRE` → owner `14` (was 12), still `readiness="future"` and
  unregistered; **not** an alias of `FUNDING_WINDOW_EXPIRE` (D-12-10).

### Deliberately absent

Funding orders, capture/release/refund, reconciliation, work execution,
attendance, daily/hourly work units, disputes, provider calls, and any
`jobs.payment_mode` column. `FUNDING_WINDOW_EXPIRE`, `FUNDING_REMINDER` and
`BOOKING_EXPIRE` stay unregistered and unscheduled.


### Final merge gate corrections (2026-12-12)

Three genuine defects found while gathering the owner's 19 evidence areas, all
corrected within the approved scope; no new framework, no new dependency, no
second offer table (D-12-13, D-12-14, D-12-15).

- **Offered-term immutability was completeness, not immutability.** `mokama_app`
  holds column-level `UPDATE` on all fifteen `job_requests` columns, so the three
  provenance columns could be rewritten after the worker saw the offer. Added
  `guard_job_request_offer()` + `trg_job_request_offer_immutable`, mirroring
  `guard_booking_assignment_terms()`: all `DELETE`s refused, one-time attach from
  all-`NULL`, every later change to `offer_snapshot`/`payment_mode`/
  `offer_version` refused — including clearing them or changing all three
  together. Lifecycle columns stay writable.
- **A reopened listing could lose its timer forever.** `_rearm_job_expiry`
  hard-coded generation `2`; the second reopen cancelled the live `JOB_EXPIRE` and
  could not recreate it, leaving the listing `OPEN` and unexpirable. It now
  supersedes with `latest_generation() + 1`, refuses to arm a deadline that has
  already passed, and closes the listing instead.
- **A terminal request made its listing immortal.** `JOB_EXPIRE` treated any
  request row as a commitment, so once an offer was rejected/withdrawn/expired the
  handler no-opped forever. The probe is now `pending_request_exists`; the handler
  also re-arms a listing it finds unarmed with a future deadline.
- Documentation of the *effects* a later prompt must know: request rows can never be
  deleted (the grant persists, the trigger refuses), and `any_request_exists`
  remains the history test, not the commitment test.

### Narrow integrity clarification (2026-12-12)

The guard originally permitted one `NULL` → populated transition as a legacy
repair path. A probe showed that ordinary runtime access could use it to attach an
arbitrary offer to a legacy `PENDING` request and then **accept it into a booked
assignment** — a reconstructed agreement the worker was never offered
(`verify_offer_matches_job` compares the offer with the live job, so copying the
job's terms passes it). That path is **removed** (D-12-16): a request without
offered terms can never acquire them. `INSERT` of a new offer, lifecycle writes
and existing legacy rows are unaffected; legacy rows stay permanently
unacceptable. Regression:
`test_a_legacy_request_can_never_acquire_offered_terms` (actual `mokama_app`
credentials; 15 tests in `test_requests_grants.py`).

Evidence added under the gate (no behaviour change):
`test_requests_grants.py` (14) proves each prohibited offer write as
`mokama_app`, the accepted-assignment terms likewise, and the single offer home;
`test_requests_reopen.py` (7) pins supersession, generation growth, unexpirable-
listing repair and cancellation atomicity; `test_requests_service.py` adds lock-
wait-synchronised concurrent acceptance, concurrent answered-response fairness,
the exact 300-second Honour boundary, the ESCROW→RECORD_ONLY drift refusal, TTL
drift not rewriting a deadline, and `uq_booking_assignments_active_job`;
`test_requests_scheduler.py` adds the real `SchedulerEngine.tick()` path with a
stale-fence rollback and a real `OutboxPublisher` materialization;
`test_requests_api.py` adds a full log/diagnostic confidentiality sweep with
synthetic markers; `test_migrations.py` adds the Prompt 12 upgrade/downgrade
round-trip including the downgrade's own refusal path.


## Prompt 11 — final merge gate (2026-12-11)

Owner acceptance review of PR #15 raised three questions and one evidence gap.
All were resolved with targeted regressions; no broad audit, no new weights, no
new dependencies.

- **Same-day eligibility corrected (D-11-15).** Discovery's work-start gate
  compared the start *date* with today in IST, hiding an OPEN job whose first
  shift was still ahead later the same day. E12 lists no start-date clause, the
  Prompt 10 creation contract rejects only a job whose **first shift has begun**
  (employment-local), and `JOB_EXPIRE` runs at the following local midnight. The
  gate is now `now < start_date @ start_time` in `Asia/Kolkata`, shared by blast
  eligibility, job-specific discovery, the feed (SQL) and interest operations,
  with a SQL↔Python parity regression.
- **`available_only` default corrected (D-11-17).** Both search routes shipped
  `default=false`; the plan specifies `default=true`. Fixed; the flag still
  applies to directory search only and never admits an unavailable worker into
  blast selection or a job-scoped eligible set.
- **Interest batching order-dependence fixed (D-11-16).** The batcher inferred
  "the activation just written" as the last row of an `ORDER BY created_at, id`
  window; with a shared clock reading and random UUID tie-breaks that is an
  arbitrary worker, which could alert the wrong employer, emit a fourth
  individual alert instead of the summary, or collide on the outbox key and fail
  the request. The occurrence is now passed explicitly and the rank is computed
  as a set difference, so it is order-independent.
- **Evidence added (no behaviour change):** real publisher materialization of
  all three notification types with en/hi/or rendering and replay safety; two
  independent-session concurrency regressions (interest daily quota, per-worker
  blast cap) synchronized on an observed PostgreSQL lock wait; legacy
  reconciliation proven to flow through claim → registered handler →
  completion; worker/employer consent role-scoping regression.
- Tests: 1003 → **1010 passed, 0 skipped, 87.81%** coverage; discovery module
  **80% → 84%**.

## Prompt 11 — Discovery and Matching (2026-12-11)

- New capability on `arena/e962828e-mokama-v1` (base `5f604e4`, merged PR #14):
  exactly six endpoints — `GET /api/v1/workers/search` (employer, scored,
  no breakdown), `GET /api/v1/admin/workers/search` (REVIEWER+, with
  `score_breakdown`), `GET /api/v1/jobs/feed` (worker, `WORKER_BROWSE_ENABLED`
  gated), `POST/DELETE /api/v1/jobs/{id}/interest` (POST gated, DELETE never),
  `GET /api/v1/jobs/{id}/interests` (owning employer; 404 for missing job or
  non-owner). `POST /api/v1/jobs` is externally unchanged and gains only the
  atomic `MATCH_BLAST` trigger.
- Binding ranking = E12 with the M6 fairness correction (U-1..U-12,
  D-11-xx in docs/DECISIONS.md): SQL↔Python score parity, pinned 0.7 pincode
  proximity, deterministic tie-breaks, eligibility before ranking.
- Durable Mode A integrations: `MATCH_BLAST`
  (`MATCH_BLAST:job:{job_id}:v1`, tier-first selection block > district >
  pincode, size/quota backfill, per-recipient outbox events, engine-agnostic
  registry routing), `AVAILABILITY_EXPIRE` (clears only the stale flag, never
  Honour), `INTEREST_BATCH_SUMMARY` (U-10: first three distinct firsts alert,
  one summary per window with `count = distinct − 3`, terminal-job no-ops).
- Interest accounting: append-only `job_interest_events` (from_status
  `NULL|WITHDRAWN → ACTIVE` occurrences), idempotent posts, reactivation,
  IST-day activation quota (`INTERESTS_PER_WORKER_PER_DAY`, withdrawals never
  refund). Availability: 86400 s TTL, supersede/cancel semantics,
  `effective_available` at read time. Legacy reconciliation schedules ≤ 20
  eligible jobs oldest-first per authorized run, identity-reusing, never
  fabricating history.
- Schema: migration `20261211_e91f4d0a72c3` (+1 table `job_interest_events`,
  +4 indexes incl. `ix_honour_events_reliability_window`;
  66 → 67 application tables; single head `e91f4d0a72c3`; downgrade refuses
  when populated). Five new settings (`WORKER_BROWSE_ENABLED` default false,
  `AVAILABILITY_TTL_SECONDS`, `MATCH_BLAST_SIZE`,
  `MATCH_BLASTS_PER_WORKER_PER_DAY`, `INTERESTS_PER_WORKER_PER_DAY`).
- Defects found by the §34 suite and fixed: `latest_consent` hardcoded the
  employer role (worker consent recheck could never pass, D-11-13); the
  booking-overlap predicate crashed on jobs without shifts (empty `or_()`,
  D-11-14); candidate rows lost `profile_id` (worker_trades FK target);
  Range comparison used the wrong comparator.
- Tests: the complete §34 list — 29 new integration tests in four files
  (ranking/eligibility, blasts/availability, interests/quota/batching,
  auth/privacy/deployment) on real PostgreSQL + Redis with independent
  sessions and real ASGI clients. Full suite **1003 passed, 0 skipped**
  (974 baseline preserved + 29), coverage **87.47%** (floor 85%),
  discovery-module coverage **80%** (reported separately). ruff, ruff format,
  strict mypy (132 files) clean. Docs: MATCHING.md, PERFORMANCE.md,
  DECISIONS.md D-11-01..D-11-14.


## Prompt 10 acceptance-evidence closure — regression tests only (2026-12-11)

- Test-only follow-up to Prompt 10 (PR #12, whose unauthorized self-merge is
  recorded on that PR and is not re-narrated here): 20 targeted regression
  tests closing the acceptance evidence gaps the post-merge review identified.
  **No** runtime feature, business rule, dependency or schema change — 66 app
  tables, single head `b4d19c73ae62`, `orjson` stays absent, all 954
  pre-existing tests preserved.
- Concurrency (gap 1): two real 2-connection interleavings on PostgreSQL row
  locks with explicit event sync and the documented lock order
  `users → user_roles → employer_profiles` — authority change losing the race
  rejects the mutation with zero side effects; winning the mutation serializes
  the suspension and later requests see it.
- Job-code identity (gap 2): the one-million sequence milestone through the
  real `JobService.create` path yields the complete `JOB-2027-1000000` (IST
  year, `String(32)` capacity, DB uniqueness, documented gap-on-rollback), and
  the legacy-collision probe is now a permanent migration regression: upgrading
  from `a7c3f5e82b41` preserves `JOB-2025-000042` / `JOB-2024-000007` /
  `LEGACY-1`, leaves `last_activity_at` NULL, seeds the sequence above existing
  suffixes and can never collide.
- Idempotency, provenance and boundaries (gaps 3–5): HTTP idempotency expiry
  against the real store ends dedupe without erasing durable status-event
  identity; reads, failed edits, stale/no-op edits and replays never refresh
  activity provenance; a substantive edit refreshes the anchor but an earlier
  start-date deadline stays authoritative at exact FrozenClock borders.
- Scheduler no-ops and atomicity (gaps 6–7): `job_missing`,
  `deadline_superseded` (start date, activity anchor, retuned idle policy) and
  `state_moved_on` are safe no-ops through the registered handler (the
  stale-generation supersession test is reused, not duplicated); creation,
  completion-persistence and notification-intent failures each roll back the
  whole transaction with recoverable claims and exactly one committed retry.
- Notifications and restricted runtime (gaps 8–9): the real OutboxPublisher
  materializes `job_cancelled` / `job_expired` with recipient ownership, typed
  parameters, localized rendering, replay dedupe, no `job.created`, no
  premature worker matching and no false provider delivery; the whole
  `JOB_EXPIRE` lifecycle runs as `mokama_app` through the runtime engine with
  the exact ten outbox lifecycle UPDATE grants re-verified unchanged.
- Append-only history and confidentiality (gaps 10–11):
  `job_status_events` UPDATE/DELETE/TRUNCATE are all rejected by the database
  with the original records surviving; captured logs, error diagnostics,
  unauthorized response projections, status-event metadata and outbox payloads
  contain none of the synthetic sensitive markers.
- Tests added: `test_jobs_lifecycle.py` +7 (38), `test_jobs_expiry.py` +9 (17),
  `test_jobs_grants.py` +2 (6), `test_migrations.py` +2 (7 Prompt 10 cases).
  Full suite: **974 passed, 0 skipped** (491 unit, 483 integration), **88.16%**
  coverage vs the 85% floor. No new runtime defects: every injected failure
  behaved exactly per the approved failure contract.

## V3.1 security hotfix — vulnerable `orjson` dependency removed (2026-12-11)

- `pip-audit --strict` reported four advisories with **no fix version** against
  the pinned `orjson 3.13.0` (the newest release on PyPI):
  PYSEC-2026-4403 / CVE-2026-111182 / GHSA-8w9h-qcf8-jg86 (hash-colliding key
  cache in `loads()`), PYSEC-2026-4404 / CVE-2026-111186 / GHSA-gxwc-9pfr-x84p
  (heap overflow in compact-list `dumps()`), PYSEC-2026-4405 / CVE-2026-111189
  / GHSA-xx49-6mph-j9xm (released-`memoryview` read in `loads()`), and
  PYSEC-2026-4406 / CVE-2026-120506 / GHSA-x24x-6cph-g679 (heap corruption in
  nested-array `dumps()`). Reproduced against both lockfiles.
- Investigated origin: `orjson` was a **direct, mandatory** pin inherited from
  the Prompt 00 bootstrap list. It was not transitive (no dependency requires
  it) and it was **never used** — no import in `app/`, `tests/` or `scripts/`,
  no `ORJSONResponse`, no `default_response_class` or `json_serializer`
  override. All serialization already goes through stdlib `json`.
- Remediation (priority A, removal): dropped `"orjson>=3.10,<4.0"` from
  `pyproject.toml` and `"orjson"` from `scripts/build_lock.py`'s expected list.
  `requirements.lock` (51→50 packages) and `requirements-dev.lock` (112→111)
  each lose exactly one line; **no other version changed**.
- Added `scripts/build_lock.py --constrain` so the approved generator can
  regenerate a security hotfix while holding every existing pin. Without it a
  plain `make lock` would also have drifted fastapi, boto3/botocore, idna and
  pyotp, which this hotfix does not authorise. See D-SEC-01.
- No runtime code changed: `JSONResponse` still emits `ensure_ascii=False`
  compact JSON (Odia/Hindi literal), canonical idempotency fingerprints, JWT,
  cursor signatures, JSONB/Redis payloads and durable identities are
  byte-identical by construction.
- Verification: production-lock, development-lock and installed-environment
  audits all clean; strict mypy 202 files; ruff, docs, Docker and workflow checks
  green; `alembic check` clean at head `b4d19c73ae62` with 66 application tables
  and no new migration; **947 passed, 0 skipped** (484 unit, 463 integration),
  **88.08%** coverage vs the 85% floor. Residual non-application finding: the
  sandbox's interpreter-bundled `setuptools 66.1.1` is vulnerable but is not in
  either lockfile and is not an application dependency (reported, not hidden).
- This is a security hotfix only, not Prompt 11, and not the Prompt 10
  evidence-gap work.

## Prompt 10 — Job management (2026-12-11)

- Added the `b4d19c73ae62` additive migration after `a7c3f5e82b41` (one head,
  66 tables unchanged): global `jobs_code_seq` (no yearly reset, no truncation,
  `USAGE` to `mokama_app` only), `job_status_events.occurrence_key` with a
  partial unique index as durable transition identity, `jobs.last_activity_at`
  for the idle rule, `ix_jobs_employer_created` for the listing keyset, and
  `ck_jobs_days_count_matches_span` (existing rows inspected first; the
  migration refuses and names the count rather than rewriting historical terms).
  Downgrade refuses while any Prompt 10 durable information would be lost.
- Implemented `app/modules/jobs/`: five routes (`POST /jobs`,
  `GET /jobs/{id}`, `PATCH /jobs/{id}`, `POST /jobs/{id}/cancel`,
  `GET /me/jobs`) over a router → service → repository layering, one state
  machine (`jobs/state.py`) owning exactly the four Prompt 10 edges and
  explicitly refusing every later prompt's edge, allowlist-only role/state
  masking (no phone, no exact address, no moderation field for non-owners), and
  creation that allocates a durable `JOB-YYYY-NNNNNN` code, writes immutable
  history and schedules `JOB_EXPIRE` in the same transaction.
- Implemented the real `JOB_EXPIRE` Mode A handler with typed deadline
  provenance, business-lock-then-fence ordering, live revalidation, and safe
  no-ops (`job_missing`, `state_moved_on`, `deadline_superseded`,
  `deadline_not_reached`, `outstanding_commitment`). Deadline changes supersede a
  pending generation, and cancel-plus-reschedule handles an already-claimed one
  so a job is never left without an expiry timer.
- Added `JOB_IDLE_EXPIRY_DAYS` (registered, distinct from `MAX_JOB_SPAN_DAYS`)
  and the `job_expired` notification in en/hi/or with an `origin` parameter;
  `job_cancelled` is now origin-aware. Catalogue counts move to 41 required / 47
  total.
- Fixed four real defects the new suites exposed: the unreachable escrow guard
  (`escrow_tranches` has no `job_id`), the state-machine edge derived from an
  already-mutated row, the superseded-while-claimed expiry generation, and the
  double-prefixed `days_count` CHECK name.
- Tests: `tests/integration/test_jobs_lifecycle.py` (31),
  `test_jobs_masking.py` (5), `test_jobs_expiry.py` (8), `test_jobs_grants.py`
  (4), `tests/unit/test_jobs_state_machine.py` (18) and five Prompt 10
  migration cases. Full suite: **947 passed, 0 skipped**, 88.11% coverage.

## Prompt 09 — Durable scheduler (2026-12-10)

- Added the `a7c3f5e82b41` additive migration after `e4a17c92d5b8` (one head):
  the existing Prompt 02 `scheduled_actions` table extended in place (66-table
  inventory unchanged) with durable all-state `logical_key`
  identity, `generation`/`original_run_at` due provenance, `result` JSONB,
  cancel/supersede columns with coherence CHECKs, `error_class`, claim/lease
  indexes and the `otp_events(created_at)` purge index. Legacy rows get the
  documented `'legacy:'||id` identity; no fabricated history. Downgrade drops
  only Prompt 09 objects (guarded).
- Reproduced and fixed the outbox privilege defect (§24): with the real
  `mokama_app` role, `UPDATE outbox_events` failed (`InsufficientPrivilegeError`)
  on scratch DB `mokama_outbox_repro`; the migration grants **column-level**
  UPDATE on exactly the 10 publisher columns (INSERT/SELECT table-level only;
  DELETE/TRUNCATE and payload UPDATE remain denied — verified after).
- Implemented the scheduler infrastructure (`app/modules/scheduler/`):
  idempotent `schedule`/`cancel`/`reschedule`/`supersede` inside the caller's
  transaction, exact-identity logical keys unique across all lifecycle states,
  payload-conflict rejection, generation supersession, business-locks-first
  fence contract (5 s lock timeout), and the E11 dispatcher
  (`workers/scheduler_loop.py`): 15 s tick, ≤ 50 `FOR UPDATE SKIP LOCKED`
  claims, 120 s leases, durable claim-time attempts, expired-lease reclaim,
  exact no-jitter backoff 30/120/600/3600/3600 s with terminal `exhausted`
  failure + `scheduler.action_failed` audit + admin alert, and the
  `mokama:scheduler:heartbeat` readiness contract (`/readyz` fails when the
  heartbeat is missing or > 60 s old; lag = now − oldest due run_at).
- Six production handlers (no synthetic handlers, unimplemented types fail
  observably): `HONOUR_VERIFY` (Prompt 08 `run_verification`), `LEDGER_VERIFY`
  (F7 items 4–6 read-only DB checks with content-deduplicated
  `ledger.verify_mismatch` findings), `APPROVAL_QUEUE_SLA_20H/_24H` (live
  revalidation, admin-only reminders, never auto approve/reject),
  `OTP_LOG_PURGE` (J4 30-day hashed-only), `RETENTION_JOBS` (12-month
  notification retention preserving provider evidence and protected types).
  Mode B handlers use a persisted replay-stable state map (per-operation
  completion keys) so crashes resume without duplication.
- Wired producers: approval submissions schedule both SLA timers in the same
  transaction (`users/service.py`), review decisions cancel them
  (`admin_console/reviews.py`, tolerating already-fired timers), and a bounded
  idempotent reconciliation covers pre-Prompt 09 submissions without
  fabricating historical alerts. Recurring IST maintenance occurrences use
  per-type/per-local-date identity with latest-due-only catch-up.
- Added the `scheduler_action_failed` catalogue type (en/hi/or; admin-only) and
  the timer manifest covering all §28 canonical action types (superset with the
  Part M8 narrative timer names; see `docs/SCHEDULER.md`).
- Tests: §28 matrix + identity/claim-fencing/cancel-supersede/atomicity/
  retry-crash/recurrence/HONOUR_VERIFY/SLA-maintenance/restricted-runtime/
  heartbeat evidence sets (`tests/integration/test_scheduler.py`,
  `tests/unit/test_scheduler_contracts.py`); preserved the 818-test baseline
  with the thread/greenlet isolation and ≥ 85 % coverage floor.

## Prompt 08 — Honour Score, event history and appeals (2026-12-10; merge gate complete, PR #10)

- Added the `e4a17c92d5b8` additive migration (single Alembic head; no new
  tables): honour provenance columns `assignment_id`/`reverses_event_id`/
  `appeal_id`, composite same-subject and appeal-binding FKs, one-reversal-per-
  original uniqueness, widened one-optional-scope CHECK and the deferred
  assignment-party trigger, with a downgrade guard over populated evidence.
- Implemented the Honour engine (`app/modules/honour/`): settings-backed
  weights with the fixed 0..100 clamp, request+effective persistence, durable
  Part D7 replay identity, profile-row-first locking with in-transaction
  eligibility recheck (atomic fast-accept daily cap), typed allowlisted
  evidence, zero-weight fairness invariants, binding counters with floor 0,
  owner history with signed caller-bound cursors, the appeal lifecycle with
  forward compensation (−effective, clamped, one reversal, no reversal of a
  reversal), bounded administrator adjustment with recent password+TOTP proof,
  and the unscheduled `HONOUR_VERIFY` handler with deduplicated alerts and no
  auto-repair.
- Added the `honour_appeal_decided` notification (en/hi/or) covering both
  outcomes plus any correction in one immutable message; `honour.score_changed`
  is emitted only when the effective delta is nonzero and never for
  corrections or zero-weight request events. 22 `honour.*` i18n message keys.
- New endpoints: `GET /api/v1/me/honour`,
  `POST /api/v1/me/honour/events/{id}/appeals`, `GET/POST
  /api/v1/admin/honour/appeals…` and `POST /api/v1/admin/honour/adjust`
  (moderator + super_admin; support denied).
- Tests: 818 passing (453 unit / 365 integration, zero skips) at 87.75%
  coverage against the 85% floor on real PostgreSQL 16 + Redis 6.2, including
  concurrency (independent sessions), replay/conflict identity, fairness
  boundaries and exemptions, clamped reversal and counter rollback, admin
  proof/limits/audit, notification dedupe and verify snapshot behaviour.
- Merge gate (2026-12-10): D-08-03 resolved and approved (worker +5 with the
  worker counter, employer requested delta 0 with the employer counter only,
  the separate +3 `employer_on_time` reward keeps its own eligibility). Three
  genuine defects corrected: dispute win/loss events are now bound to the
  decided outcome (a split or neutral decision can never be scored as a win or
  loss), malformed producer evidence raises the validation envelope instead of
  an unhandled error, and HONOUR_VERIFY now counts eventless profiles under
  the missing-genesis baseline as documented. Focused merge-gate evidence in
  tests/integration/test_honour_merge_gate.py (25 tests) plus the backup-code
  recent-TOTP denial in tests/integration/test_admin_security.py.

## Prompt 07 — notifications, delivery and transactional outbox (2026-12-09; submitted for review)

- Added the `1bd7c0ba45f3` additive migration, reusing existing tables and
  preserving one Alembic head. User-scoped stream sequence, immutable rendering
  snapshot, operation/receipt identity, and outbox lease/fence columns are
  backfilled without rewriting historical business event keys.
- Added 39 required notification codes with English, Hindi and Odia catalogue
  entries, five additional existing-event integrations, in-app inbox and
  preferences APIs, signed caller-bound cursors and an authenticated SSE replay
  endpoint. Hindi/Odia text is explicitly unreviewed machine translation.
- Added fenced PostgreSQL outbox and delivery workers, retry/lease defaults,
  Redis wake-up hints, fail-closed provider and receipt contracts, daily cap
  gates, quiet-hour deferral, and trusted recovery receipt evidence. No
  production provider or recovery finalization is enabled.
- Added focused PostgreSQL/Redis integration and migration-preservation coverage;
  updated schema, API, operations and decision docs. Local `make ci-tests` passed
  291 integration + 415 unit tests (706 total, zero skips) at 86.69% overall
  coverage (71% for the notification package); strict mypy, Ruff, Alembic drift,
  docs, Docker config, workflow syntax, lockfile and dependency audit also passed.
  Exact-head GitHub matrix checks remain the merge gate; see `docs/PROGRESS.md`.

## Prompt 06 — admin security and review (2026-12-09; MERGED into main at `a716bc35b0acfc3c8dad8b8925300b8e1715c10e`)

- Added separate admin credentials, mandatory TOTP enrollment, single-use
  backup codes, rotating sessions, recent-auth guard and explicit RBAC.
- Added audited operator bootstrap, protected support provisioning, account
  lifecycle, typed maker/checker role grants, and scoped review/evidence APIs.
- Added typed settings writes with a narrow PostgreSQL writer and post-commit
  cache invalidation. Kept 66 tables at `0008_admin_security`.
- Added a synthetic-only guarded recovery finalizer. No public identity
  mutation or notification delivery. See `docs/ADMIN_SECURITY.md`.

## Prompt 05 — profiles and verification (2026-12-09; MERGED as PR #7)

- Reused Prompt 04 worker/employer placeholders, independent role assignments, consent, File and review records. Added locked profile completion, declaration-only adult status, active reference checks, trades/primary, 24-hour availability and limited public profiles.
- Added server-controlled synthetic test notice catalogue, role-scoped consent history and withdrawal; production legal activation stays closed. Verification submissions and profile changes remain pending unless explicitly eligible.
- Added 0007 schema provenance/immutable file finalization, private local and versioned S3 boundaries, development scan-skipped state, recovery-scoped file FKs and capability-only pending recovery evidence/status. No review decision, notification or payment operation. See `docs/PROFILE_FILE_VERIFICATION.md` for limitations.


## Prompt 04 — corrective authentication work (2026-12-08, MERGED as PR #6)

- Fixed the restricted-runtime test DSN: SQLAlchemy's display string masks a
  password; rendered the synthetic test-only DSN with the password for the
  actual runtime connection. Added assertions that the connected role is
  `mokama_app`, has no elevated role attributes and owns neither `public` nor
  `auth_sessions`.
- Added incomplete worker/employer profile creation and explicitly pending,
  unaccepted, role-scoped terms/privacy consent placeholders. Minimal nullable
  schema relaxations in the unmerged `0006_auth_sessions` migration allow these
  placeholders without fabricated profile details or consent grants.
- Added durable OTP-required PIN state after five failures; correct-purpose OTP
  reset is now required and recent OTP session is rechecked transactionally
  before PIN set. Added per-route auth rate limits, OTP reset and phone recovery
  cases, configured Turnstile verification boundary, and public pending-only
  lost-phone recovery that does not change identity without later review.
- Added real PostgreSQL/Redis tests for OTP consumption after database failure,
  independent-client OTP consumption, dual-role placeholders, PIN reset, normal
  phone change/revocation, pending lost-phone state, and concurrent refresh/replay
  and session ownership transitions. Full corrective validation and exact-head CI
  were completed before merge; production SMS/CAPTCHA and old-number notice delivery
  require external provider configuration.

## Prompt 03 — reference data (2026-12-08, implemented)

- Migration `0005_reference_data_contract` (head): nullable Hindi and Odia names
  with review status; namespaced LGD and Census codes; activity and sort order on
  geography; `settings` key format; runtime role read-only for reference data and
  settings. Downgrade refuses instead of discarding data. See
  `docs/SCHEMA_INVENTORY.md`.
- Typed settings registry (63 entries, 62 seeded, 12 public). Settings service
  with a 60 s monotonic TTL, coalesced refresh, Redis invalidation on
  `mokama:settings:invalidate` published after commit, a reconnecting listener
  cancelled in lifespan, and fail-closed reads on database failure.
- Operator commands: `make seed` (`scripts/seed_reference.py`) and
  `make import-locations` (`scripts/import_locations.py`). The `seed` target was a
  no-op and now runs the seed. Both are idempotent and report counts. The importer
  validates the full dataset before writing, and refuses synthetic data unless
  `--allow-synthetic` is given (never in prod). See `docs/DATA_IMPORT.md`.
- Six public endpoints under `/api/v1/ref`: states, districts, blocks, trades,
  employer-categories and config. Active items only, stable order, ETag and 304,
  `Vary: Accept-Language`, 404 for unknown or inactive parents, 422 for malformed
  IDs, and a strict `/ref/config` allowlist.
- Production geography is **not** imported. No verified LGD export is in the
  repository, so Odisha geography is incomplete. No codes were invented.
- Pincodes are deferred (D3). Two `PaymentMode` enums remain, documented and not
  refactored (D-03-15).
- Documentation: `docs/DECISIONS.md` D-03-01 to D-03-15; `docs/PROGRESS.md` row 03
  set to IMPLEMENTED and row 02 corrected to MERGED; `docs/HANDOVER.md` corrected.

## Prompt 02 — database schema and migrations (2026-12-08, merged as PR #4)

- Added 64 Prompt 02 ORM tables across identity, reference, jobs, work, payments,
  disputes and trust/operations while preserving Prompt 01's
  `idempotency_keys` table.
- Added a single Alembic chain from `0001_idempotency_keys`: required PostgreSQL
  extensions, frozen business-schema DDL, restricted runtime permissions and
  ledger protections, then immutable terms/timezone refinements. Inventory:
  `docs/SCHEMA_INVENTORY.md`.
- Added real-PostgreSQL migration and invariant coverage for full inventory,
  preserved Prompt 01 rows, booking-range adjacency/overlap/concurrency,
  composite FKs, pending-request and durable event keys, balanced ledger posting,
  immutable terms, and a real restricted-role login with PUBLIC/inheritance/DDL
  privilege checks.
- Local gates: **155 integration + 290 unit tests passed**; full suite **445
  passed**, coverage **94.16%** (85% floor). Ruff/format and strict mypy passed;
  docs and Docker config validators passed; runtime `requirements.lock` audit
  found no known vulnerabilities. PostgreSQL 16.16 and Redis 6.2.14 were used.
  GitHub CI is still pending; Docker build/runtime remains unverified here.
- Payment provider behavior and nightly ledger verification remain deferred;
  no payment outcome is fabricated and no Prompt 03 work has begun.
- Payment provider behavior and nightly ledger verification remain deferred;
  no payment outcome is fabricated and no Prompt 03 work has begun.


## V3 specification revision
- Revised contracts and all 25 prompts; added preflight, progress, handover, release gates. No backend implementation claimed.

## V3.1 — capability evidence integration
- Included original capability report; updated preflight, pinned observed sandbox tool versions and added service verification. Arena execution pending.

## Prompt 00 — Project bootstrap (2026-12-08)

First implementation entry. Environment: Arena sandbox, branch
`arena/73cd857f-mokama-v1`, base `fe05e299`.

**Repository skeleton** (Part C2): `app/{main.py,api,core,modules/*,workers,db/{models,migrations,seeds}}`,
`tests/{unit,integration,factories}`, `scripts/`, `docker/`, `.github/workflows/`.
All 17 domain module packages exist as documented placeholders with no business
logic.

**API** — `app/main.py`
- `create_app()` factory with a lifespan that creates and disposes the SQLAlchemy
  async engine and the Redis client exactly once per process.
- Request-correlation middleware: accepts or generates `X-Request-ID`, validates
  its length/printability, returns it on every response and binds it to logs.
- CORS only when `ALLOWED_ORIGINS` is set; `*` is refused in production.
- Standard error envelope for HTTP errors, validation failures and unhandled
  exceptions.
- `GET /healthz` — process liveness, 200 even when both dependencies are down.
- `GET /readyz` — real PostgreSQL and Redis probes with bounded timeouts;
  requires PostgreSQL major 16 and all four extensions; 503 on failure.

**Configuration safeguards** — `app/core/config.py`
- Production start-up is refused for `PAYMENT_MODE=MOCK`, default/short
  `APP_SECRET`/`JWT_SECRETS`/`OTP_HMAC_SECRET`, non-empty `TEST_PHONE_NUMBERS`,
  wildcard CORS, and `STORAGE_BACKEND=local`. All violations are reported
  together; secret values are never echoed.
- Comma-separated list parsing for `ALLOWED_ORIGINS`, `JWT_SECRETS`,
  `TEST_PHONE_NUMBERS`, with E.164 validation.

**Background components** — `app/workers/`
- ARQ `WorkerSettings` with no functions, scheduler loop and outbox publisher as
  explicit placeholders that raise rather than idle, and `describe()` output that
  matches `/readyz` (`not_implemented`, `required: false`).

**Test foundation** — `tests/`
- 84 tests: 31 configuration-safeguard, 21 isolation-guard, 14 health/readiness
  integration, 7 placeholder-contract, 11 repository-check.
- `app/core/testguards.py` refuses non-test databases and Redis database 0;
  enforced by both `tests/conftest.py` and `scripts/check_test_environment.py`.
- Integration tests use real PostgreSQL 16.16 and Redis 6.2.14 from the sandbox,
  and cover readiness failure for an unreachable database, an unreachable Redis,
  both down, and a blackholed host (bounded timeout).

**Build and quality**
- `pyproject.toml`: `requires-python >=3.11,<3.13`, runtime and dev dependency
  ranges, ruff (E/W/F/I/N/UP/B/A/C4/SIM/ASYNC/RUF/S), strict mypy for `app/`,
  pytest config with `integration`/`unit` markers.
- Reproducible `requirements.lock` (50 packages) and `requirements-dev.lock`
  (111 packages) built from a clean virtualenv by `scripts/build_lock.py`;
  pip-audit: no known vulnerabilities in either.
- `docker/Dockerfile` (multi-stage, non-root, `/healthz` healthcheck),
  `docker-compose.yml` (api, worker, postgres:16 with all four extensions via
  init SQL, redis:7, minio, optional mailpit).
- `Makefile`: up/down/logs/migrate/makemigrations/seed/test/test-unit/test-int/
  lint/format/typecheck/audit plus `sandbox-up`, `sandbox-down`, `sandbox-env`,
  `sandbox-verify`, `test-sandbox`, `coverage`, `docs-check`, `docker-validate`.
- `.github/workflows/ci.yml`: Python 3.11 and 3.12 matrix with `postgres:16` and
  `redis:7`, locked install, extension setup, isolation gate, ruff, mypy, docs
  consistency, Docker consistency, pytest with coverage, and `pip-audit`.
- `.pre-commit-config.yaml` with ruff, mypy, docs/Docker checks and two
  secret/virtualenv commit guards.

**Documentation**
- `README.md` (prerequisites, both run modes, health semantics, gates, layout).
- `docs/DECISIONS.md` — 15 Prompt 00 decisions recorded.
- `docs/PROGRESS.md`, `docs/HANDOVER.md` — command evidence with PASS/FAIL/NOT RUN.

**Not done in this prompt (explicitly deferred):** business logic, database
schema and migrations, auth, `app/core` platform modules owned by Prompt 01
(clock, unit of work, idempotency, rate limiting, masking, i18n, pagination),
scheduler/worker functionality, real provider adapters. Docker build and
`docker compose up` were not executed (no Docker in Arena). Production/staging
deployment is unverified.

## Prompt 00 — pre-merge review corrections (2026-12-08)

Owner review of PR #2 found five defects; all are fixed in the same PR, with
tests that would have caught them.

- **Readiness redaction (High).** `/readyz` is unauthenticated but returned the
  internal host and port from driver errors
  (``Error while reading from 10.20.30.41:6379``). Added
  `app/core/redaction.py` (DSN credentials, labelled secrets, private IPs,
  non-standard ports) and wired it into the database and Redis probes. Loopback
  on the standard ports stays readable.
- **CORS wildcard bypass (Medium).** `ALLOWED_ORIGINS=[" * "]` passed the
  production check when `Settings` was built directly, because only the
  environment path stripped whitespace. The check now compares `strip()`ed
  values and list input is normalised.
- **Silent integration skips (High).** `pytest -m unit` never selected the
  integration files, so a run where every integration test skipped still
  succeeded. The marker is now applied by directory, and
  `tests/integration/test_suite_execution.py` adds three meta-tests that fail -
  never skip - without real PostgreSQL 16 (plus the four extensions) and Redis
  in the test namespace. CI has explicit `-m integration` and `-m unit` gates.
- **No coverage floor (Medium).** `--cov-fail-under=85` is now enforced in CI and
  in `make coverage`; `make ci-tests` mirrors the three CI gates locally.
- **Dead fixture (Low).** `app_client_app` was an unused async generator; it is
  now a plain fixture returning the app.

Also fixed while verifying: the redaction helper's DSN pattern did not cover the
Redis-style `redis://:password@host` form (caught by its own tests), and
loopback-on-a-dynamic-port was initially left unmasked.

Test totals: 84 -> 116 (96 unit, 20 integration). Coverage 88.75%, floor 85%.
No business logic, schema, endpoint or deployment change was introduced.

## Prompt 01 — Core platform (2026-12-08)

Base `288b1d9` (Prompt 00 merged). Infrastructure only: no business table, no
business endpoint, no auth flow, no payment logic.

**Configuration — `app/core/config.py`**
- All **37** Part C5 variables are present in `Settings` and `.env.example`.
- Production start-up additionally refuses console SMS, `S3` storage without a
  bucket, AI enabled with a fake provider, and a malformed `SENTRY_DSN`.
- New knobs: `IDEMPOTENCY_TTL_SECONDS` (24 h), `CURSOR_TTL_SECONDS` (24 h),
  rate-limit defaults, request-id limits.
- `safe_summary()` renders the effective configuration without secrets.

**Unit of work — `app/core/uow.py`**
- Exactly one transaction per use case; commit on success, rollback on failure;
  the session is always closed, including on cancellation.
- Nested or repeated use is rejected, repositories cannot commit, locking helpers
  are transaction-bound, and a ContextVar guard plus
  `assert_no_active_transaction()` — the hook future external provider adapters
  must call — refuse network work inside an open transaction.

**Persistent idempotency — `app/core/idempotency.py` + migration `0001`**
- Atomic reservation (`INSERT ... ON CONFLICT DO UPDATE ... RETURNING`), never
  check-then-act; keys scoped to caller scope + operation identity, with length
  and format validation.
- Deterministic fingerprint over method, operation identity, path and body; a
  mismatch is `409 IDEMPOTENCY_KEY_REUSED`.
- Fenced ownership: token + lease validated under row lock; a stale owner can
  never complete or release a reclaimed reservation.
- Business mutation and replay record commit in one transaction; replay never
  returns `Set-Cookie`/`Authorization`; expiry is 24 h by default.

**Rate limiting — `app/core/redis.py`, `app/core/ratelimit.py`**
- Sliding window in Lua (Redis 6.2 and 7 compatible), accurate across instances,
  bounded memory, correct `Retry-After` and `RateLimit-*` headers.
- Policies: `default` 60/60 s; `otp_request` 5/300 s and `login` 10/300 s
  fail-closed; `public_read` 120/60 s may degrade. An outage is HTTP 503
  `RATE_LIMIT_UNAVAILABLE` unless both the policy and the setting opt out.

**Security and observability**
- Argon2id verification returns a clean failure on malformed hashes;
  cryptographically secure randomness via `secrets`/`os.urandom`.
- Signed cursors bind filters, sort, version and expiry behind an HMAC.
- Recursive log redaction (nested structures, URLs, exception payloads,
  authorisation headers, passwords, OTPs, tokens, phone numbers).
- Every error response — including unhandled 500s — carries a `request_id` and
  an `X-Request-ID` header.

**Translation catalogues** — `en`, `hi`, `or` core error messages, key-for-key
consistent. The Hindi and Odia strings are **machine-generated and explicitly
marked as not human-reviewed**; they must be replaced before a production launch.

**Fixes found by the new tests**
- `dict_tracebacks` leaked frame locals (plaintext secrets).
- stdlib-formatted messages hid secrets from key-based masking.
- `RateLimiter` passed a fixed ZSET member, so the limit never fired.
- Unhandled 500s lost their correlation id.
- A test-only scratch table leaked into the schema and made migration tests
  order-dependent.

Test totals: 116 -> **385 passed, 2 skipped** (the two skips are the registered
`future_contract` payment-operation tests). Coverage 88.75% -> **91.09%**.
Migration revision `0001_idempotency_keys`; upgrade/downgrade/`alembic check`
verified against a real PostgreSQL 16. Pull request #3 against `main`, not merged.
CI: 8/8 jobs green on `d0e19f3` (py3.11, py3.12, dependency audit, workflow
syntax; both the push and pull_request runs).

## Prompt 01 — pre-merge audit corrections (2026-12-08)

Adversarial review of PR #3. Five defects were reproduced against real PostgreSQL
and Redis before being fixed; none were detectable by the suite as written.

| # | Defect | Severity | Fix |
|---|---|---|---|
| 1 | `X-Forwarded-For` trusted unconditionally: 12/12 requests admitted against a limit of 5 on the fail-closed OTP policy | **Critical** | `TRUSTED_PROXY_HOPS` (default 0) gates the header; client address taken from the right-hand end |
| 2 | A stored 4xx was replayed forever, so a validation error made the key unusable for the real retry | **High** | `REPLAYABLE_STATUS = range(200, 400)`; errors are released, not stored |
| 3 | `wait_for_completion` reclaimed a stale reservation without committing, spinning to a false `IDEMPOTENCY_IN_PROGRESS` | **High** | commit before classifying; release a takeover the waiter acquired |
| 4 | Client `X-Request-ID` accepted any printable string, so `<script>` was reflected into headers, logs and the error body | **Medium** | strict charset; unsafe ids replaced with a generated id |
| 5 | CI and `make typecheck` ran `mypy app` while the config declared `app, scripts, tests` | **Medium** | run `mypy` with the declared scope; no setting weakened |

Also corrected: `REPLAYABLE_STATUS` was defined twice (the second shadowed the
first, silently defeating the initial fix), and
`tests/integration/test_migrations.py` now separates a leaked test scratch table
from a real schema change instead of blaming the migration.

New regression tests: 15 across `test_ratelimit_dependency.py` (3 proxy-trust),
`test_idempotency_postgres.py` (3 replay/takeover), `test_error_handlers.py` (7
request-id validation), `test_uow_postgres.py` (3 commit-count/guard-reset),
`test_migrations.py` (2 leak/ownership), `test_durable_key_contract.py` (1
deferral-scope), `test_clock_pagination_security.py` (2 caller binding).

Two owner criteria were gaps rather than defects and are now implemented:
cursors can be bound to a caller (`CursorCodec.encode(..., caller=...)`), and
"commit happens exactly once" is now asserted by counting SQLAlchemy `commit`
events rather than only by observing end state.

Test totals: 393 -> **408 passed, 2 skipped**. Coverage 91.04% -> **91% (1828
statements)**. mypy: 81 files, declared scope.

### Test isolation fixes (audit follow-up)

- The migration suite runs in its own database when the role may create one, and
  otherwise serially against the shared test database. It never skips: an earlier
  `pytest.skip` fallback removed eleven tests from the integration gate, which CI
  correctly rejected.
- The rate-limit integration modules no longer call `FLUSHDB` on the shared Redis
  database; per-test unique namespaces replace the wipe.

- Validation errors: the submitted value (`input`) is redacted when an exception or
  `exc.errors()` is logged; the HTTP envelope already omitted it.

- Idempotency: a returned non-replayable response now rolls the business
  transaction back before releasing the reservation (it previously committed both).
- Migrations: the suite requires its own database and fails rather than sharing
  `mokama_test`; CI creates `mokama_migrations_test`, and
  `MIGRATION_TEST_DATABASE_URL` supports environments without `CREATEDB`.
- CI asserts PostgreSQL 16 and Redis 7 at runtime instead of trusting image tags.

## Prompt 04 — authentication (2026-12-08, implementation in progress)

- Reproduced the Prompt 03 baseline (609 passed, 0 skipped, 93.04% coverage) on
  PostgreSQL 16.16/Redis 6.2.14 before changes.
- Added user authentication routes and services using existing identity/session
  models, UoW, Redis, settings service and security primitives.
- Added Redis atomic OTP challenge/cap/cooldown/consume scripts, HMAC binding,
  provider interface and explicit fail-closed production behavior.
- Added access JWT validation, hashed rotating refresh sessions, PIN controls,
  logout/session management and phone-change/recovery state.
- Added forward migration `0006_auth_sessions` for OTP/PIN session
  proof and lost-phone recovery cooldown; no new tables.
- Added integration coverage for real Redis atomic OTP behavior and persisted PIN
  lockout after an unsuccessful API response. Full Prompt 04 gates are pending.
