# Implementation progress

## Prompt 18 — Admin console APIs (active branch, PR #23; corrective gate complete)

Branch `arena/ddc9146c-mokama-v1`, based on `main` at `ed8a656` (merged Prompt 17).
Migrations `0010_admin_ops` + `0011_safety_report_urgency` (0011 sole head; 72
application tables, no new tables):
explicit `risk_flags.status='escalated'` CHECK, `auth_sessions.restricted` marker,
`reconciliation_items` disposition columns/CHECK/index; guarded downgrade refuses
while any escalated flag, restricted session or disposition exists. Decisions
D-18-A..G (delivery), D-18-H (corrective supersessions) and D-18-I (final closure).

Delivery (commits `57fd99a..706b753`): admin RBAC extensions (D-18-A) incl.
`users.delete`/`audit.read` super_admin-only; dashboard stats (honest aggregates:
AI usage = recorded `ai_suggestions`, scheduler lag = overdue actions, failed
notifications = failed deliveries); user list/detail with audited document access,
suspend/restore/soft-delete; job list/detail, hide/unhide, force-close via
`cancel_with_settlement` with `policy`/`refund_all` modes and cumulative-exposure
maker-checker (D-18-B); risk queue review/dismiss; payments console reuse
(tranches, stuck list, retry, manual release/refund maker-checker, reconciliation
list/resolve, per-job ledger); read-mostly settings editor (D-18-D: only
`REQUEST_TTL_SECONDS` editable through `admin_write_setting`); audit viewer + CSV
(super_admin); data-requests queue (processing lands in Prompt 20); safety
blocks/reports with restricted read-only views (D-18-C/E); `HONOUR_APPEAL_OVERDUE`
timer at appeal submit; role-permission matrix test. Clean baseline on `ed8a656`
reproduced before delivery: 928 integration / 623 unit / 1,551 full, 85.85%.

Corrective gate (sections §2–§17; commits `b405af3..1352a7c` on top of delivery):

- **§2/E-3** — `refund_all` force-close refused (`409 refund_all_conflicts_with_protected_entitlement`,
  structured settlement breakdown) when it would destroy protected earned/guarantee
  entitlement; compensation percentages are never silently zeroed. (`54b880b`)
- **§3** — positive-exposure force-close is super_admin-only with maker-checker
  (maker = requester, checker revalidated; same-admin approval refused). (`54b880b`)
- **§4/E-5** — risk escalation persists explicit `escalated` status (0010 Option B);
  review requires a reason; escalation never auto-suspends. (`b405af3`)
- **§5/E-10** — restricted sessions minted only at suspended+phone-verified login,
  sticky across refresh and account restore; ordinary auth rejects restricted
  sessions unconditionally (OD-8). (`299105b`)
- **§6** — suspension notice proven end-to-end through the real `OutboxPublisher`
  and SMS delivery through the real `DeliveryWorker` to the suspended recipient.
  Tests only; behaviour was already correct. Suspended-inbox read-back was then
  `Current`-gated; the owner-approved allowlist projection landed in the final
  closure below. (`cae8afd`)
- **§7/E-11** — `delete_user` refuses with a capture-based closure-blocker inventory
  (`escrow_principal_held`, `payment_operation_in_flight`, `record_only_balance_outstanding`,
  `assignment_live`, `dispute_open`) naming every blocker before any mutation. (`d041c6b`)
- **§9** — urgent safety categories write an immediate `user_report.urgent` audit per
  report (non-urgent writes none). **Blocked-on-policy at the time:** no category
  catalogue or report/block quota values existed in the contract docs; none were
  invented. (Resolved by the final closure below; `47864bc`)
- **§10/E-16** — `GET /admin/support-queue`: one merged, permission-filtered,
  urgent-first/oldest-first actionable worklist with per-kind counts. (`b69cdfe`)
- **§11** — dashboard cache moved from in-process to shared Redis
  (`mokama:admin:dashboard:v1:{role}`, role-isolated keys, 45 s TTL); Redis failure
  degrades to fresh compute, never a wrong answer. (`235c9f6`)
- **§12/E-12** — reconciliation disposition lifecycle
  `unset → acknowledged → investigated → resolved` endpoint; legacy resolve stamps
  the same terminal disposition. (`dd09526`)
- **§13** — `GET /audit-log.csv` requires AUDIT_READ + recent TOTP + mandatory
  non-blank `reason` (422); explicit bounded `limit` (default 1000, max 5000),
  all-or-nothing (409 naming the limit, never silent truncation); export is
  self-audited (`admin.audit_log_exported`); column whitelist (no snapshots) and
  the formula-injection guard retained. (`2516921`)
- **§15** — `submit_appeal` honours the registered `HONOUR_APPEAL_SLA_SECONDS`
  setting (was hardcoded 72 h); new `honour/reconcile.py` mirrors the D-15-08 work
  pattern: batched cursor-resumable dry-run sweep restoring missing appeal timers
  at `created_at + SLA` (past-due included), cancelling stale timers on decided
  appeals, review-required for wrong/terminal timers without resurrection. (`68fd484`)
- **§17** — runtime-grant evidence: fresh-install grants verified on scratch
  PostgreSQL (table-level `arwd` for `mokama_app` on all 0010-altered tables at the
  time; narrowed to column grants by the final closure below); permanent real-role
  test executes the suspension
  cascade, restricted mint, risk escalation and disposition writes as `mokama_app`.
  Also fixed two ORM-metadata drifts `alembic check` exposed (restricted column
  COMMENT, disposition index); check is clean. (`3f3384e`)
- **§14** — no distinct open defect was identifiable in-tree beyond the items above
  (dashboard honesty sub-items were closed in delivery/§11); recorded here rather
  than silently dropped.

- **Final closure (owner items 1-6; D-18-I)** — **E-14 restored**: closed catalogue
  `unsafe_workplace|harassment|violence|wage_theft|fraud|other`; server-derived,
  persisted urgency (0011; mandatory-urgent categories cannot be downgraded,
  harassment escalates only on `immediate_danger`); 10/account/Asia-Kolkata-day
  ordinary quota enforced transactionally (429 with retry details; replays and
  rejects consume nothing; urgent bypass with same-transaction audit and immediate
  support-queue visibility; reporter masking outside `USERS_MODERATE`); blocking has
  no daily quota and a fresh block now terminates still-PENDING requests through the
  Prompt 12 edges in the same transaction (reservations/bookings/wages/disputes
  untouched; PostgreSQL-serialized races against acceptance; unblock never revives).
  **Suspended read-back**: positive 24-type allowlist projection over restricted
  sessions on the inbox endpoints only (counts/pagination/mark-read cannot disclose
  excluded notices; sticky after restore). **§14A**: four-digit suffix only,
  per-admin 30/60 s fail-closed rate limit, suffix-free audit, access logging
  disabled in app and Docker CMD. **§14C**: super_admin-only queue with
  start-processing as the sole transition (Prompt 20 still owns completion).
  **Force-close**: mandatory example extended through final mock confirmation
  (earned and guarantee RELEASE legs 10_000 + 10_000, refund 60_000 over the 80_000
  principal, balanced ledger groups, no Honour attribution, re-confirmation inert).
  **Grants**: 0010 column-scoped `mokama_app` grants on risk_flags/
  reconciliation_items (no table INSERT/UPDATE, no DELETE; original evidence
  unwritable by the runtime), re-verified on freshly rebuilt databases (single head
  0011, 72 application tables, clean `alembic check`, exact privilege matrix).

Final local gate on the corrective code head (`1352a7c`): `make check` (ruff,
format, strict mypy over 303 files), `make docs-check` (9 checks) and
`make docker-validate` pass; `make ci-tests`: integration **976 passed**, unit
**626 passed**, full **1,602 passed, 0 failed, 0 skipped**, coverage **85.86%**
(85% floor). Deltas vs the `ed8a656` baseline: +48 integration, +3 unit, +51 full.
Migration evidence: fresh install to `0010_admin_ops`, guarded downgrade refused
with populated escalated/restricted/disposition state, clean downgrade/upgrade
cycle and zero-drift `alembic check` on scratch PostgreSQL. No live escrow is
enabled; Prompt 19/20 are not started. Remote CI on PR #23 is reported by exact
SHA separately. On the final closure head the complete chained gate preserves all
1,602 prior outcomes and adds 16 tests (**992 integration / 626 unit / 1,618
passed**), coverage at or above the 85% floor (exact figure recorded with the PR
evidence); fresh-rebuild migration evidence re-run to head `0011_safety_report_urgency`.

## Prompt 19 — AI module (active branch; tracked in its own status document)

- Authoritative tracker: `docs/PROMPT_19_IMPLEMENTATION_STATUS.md`. Batch 19C-1 (authenticated STT) is accepted. Batch 19C-2 (authenticated TTS, notifications only, `shubh`, `en`/`hi`/`or`) is implemented and closed with the evidence in the tracker's 19C-2 closure record (the earlier implementation record is in the same tracker) and the owner decisions in `docs/DECISIONS.md` D-19-M.
- Migrations: head `0015_ai_tts_generation_anchor` (`0014_ai_tts_audio` adds the private TTS audio index `ai_tts_audio`; `0015` anchors retention to successful generation with `generated_at`).
- Not done: job-summary TTS (tracked follow-up, not activated), voice draft flow (19C-3), production price provisioning, and any live provider call or spend.

## Prompt 17 — Disputes and adjudication (active branch)

Branch `arena/3a7a3498-mokama-v1`, based on `main` at `9f8b7c6` (merged
Prompt 16). Migration `0009_dispute_adjudication` is the sole head: nullable
decision/fault provenance on `disputes` with coherence CHECKs, the append-only
`dispute_allocations` ledger (72 ORM-registered tables), `payment_settled_at`
on `work_days`/`hourly_sessions` (backfilled only from authoritative CONFIRMED
operations/declarations), `external_payment_records.waived_paise` with the
preserved totals equality `confirmed + balance + waived = agreed`, immutability
triggers on decision facts and append-only tables, and narrowed `mokama_app`
grants. The downgrade refuses while adjudication facts or waivers exist
(verified live on the dev database).

Delivery: `app/modules/disputes/` (service/router/handlers/schemas) implements
raise/freeze with timer arming, party messages and evidence (5 per party,
60-second audited access), the admin queue/assign/decide surface with
maker-checker at the manual-release threshold, protected-floor-first
adjudication arithmetic (unit-level HALF_UP once, sequential tranche fill),
ESCROW execution through dispute-authorized reserves and RECORD_ONLY waiver
accounting, multi-tranche settlement aggregation, fault-only Honour,
SLA/response timers with a daily overdue digest, suspended-account restricted
access (OD-8) and support masking with evidence denial (OD-9). Decisions
D-17-A..I. Evidence: 45 new tests (`test_disputes.py` 21,
`test_disputes_admin.py` 12, `test_disputes_policy.py` 12) covering the
eligibility matrix, concurrent raise, OD-4 floor arithmetic incl. odd paise,
Honour/no-stacking, replay idempotency, full-transaction rollback on Honour
and outbox failure (also closing the Prompt 16 hourly mandatory-outbox
injection gap), maker-checker and conflict of interest, RECORD_ONLY waiver
accounting, SLA time-travel, and DB-level immutability as the restricted
runtime role. Full local gate on the final tree: integration **832 passed**,
unit **621 passed**, full suite **1453 passed** with coverage **85.17%**
(85% floor) via `make ci-tests`; two further admin-detail timeline tests were
added after that run and pass locally (1455 tests total).

## Prompt 16 — Hourly work execution (active branch, replacement PR for #20)

Branch `arena/2572ab00-mokama-v1` (replacement PR for #20, which stays open for
the owner; the two branches were built in parallel from the same base, so neither
is an ancestor of the other and the content reconciliation is file-by-file), based
on `main` at `833dce1de5df2f92dc797e532ebb2924b54341a7` (merged PR #19, Prompt 15).
Migration `0008_hourly_work_execution` is the sole head: `hourly_sessions`
`clock_in_confirmed_by` / `no_show_declared_at` / O3A `payable_minutes` / O7A
`approved_additional_minutes` with `worked_requires_clock_out`,
`payable_within_worked` and `approved_within_bounds` CHECKs,
`hourly_session_events.evidence` (JSONB, strict allowlist), and the
`hourly_additional_work_authorizations` + `hourly_attendance_corrections` ledgers
(runtime SELECT/INSERT/UPDATE, never DELETE). 71 ORM-registered tables; both
downgrades refuse while their facts exist. Decisions D-16-A..D-16-N.

The Prompt 16 **final policy and delivery alignment** added the owner-approved
hourly employer-cancellation guarantee (D-16-O): the frozen 25 %/50 % percentages
applied to the immutable original contracted base session value, protecting
`max(earned_base_wage, guarantee)`, carved only from the base principal, never
beyond captured capacity, never re-paying an already released amount, with the
12 h boundary paying the guarantee but no late-cancellation Honour penalty, the
unresolved-attendance hold preserved as recorded evidence, and RECORD_ONLY
obligations without ESCROW operations. Production wage-policy and regulatory
review of that guarantee is recorded as an external launch dependency.

The Prompt 16 final acceptance gate (§1–§9) added executed HTTP, RECORD_ONLY and
concurrency evidence and corrected four demonstrated defects (D-16-I daily
self-cancel, D-16-K double bonus payment, D-16-L approval after cancellation,
D-16-N non-party read disclosure) plus the never-armed hourly no-show reminder
(D-16-M). See the gate report and `docs/CHANGELOG.md`.

The Prompt 16 review of PR #20 found 18 defects; all are corrected:
D-1 immutable funding anchor (clock-out writes `worked_minutes`/`payable_minutes`
only); D-2 approval performs settlement (ESCROW release + refund of the unearned
remainder, RECORD_ONLY obligation with 24h/72h timers); D-3 ESCROW clock-in
requires a funded base principal; D-4 bonuses funded via `topup:bonus:{session}`;
D-5 an accepted reduction is a minute ceiling applied once (never also deducted);
D-6/O7A approval can never exceed `min(payable, contracted_max)`; D-7 no-show
refunds principal, records `worker_no_show`, arms the decision timer and notifies
both parties; D-8 the clock-out reminder is a durable localized notification;
D-9 the fixtures now detect all of the above; D-10 `schedule_activation` arms the
hourly timers (no-show reminder/declare, `SESSION_REMINDER`, 24h overdue; clock-out
arms 12h/22h reminders + auto-approval); D-11 hourly audit rows use
`hourly_session`; D-12 accept/reject re-check the worker role + live role row;
D-13 one proposal namespace dispatching on the persisted owner; D-14 TTL from
`WAGE_PROPOSAL_TTL_SECONDS`; D-15 the durable timer is the single expiry writer and
the HTTP path refuses without mutating; D-16 a zero-rounded session is routed to
support review (flagged, never silently paid or forfeited); D-17 the party read
view never takes `FOR UPDATE`; D-18 one constant per policy value
(`CLOCK_OUT_OVERDUE_HOURS`).

Owner decisions: O5′ `SESSION_REMINDER` is the only hourly clock-out reminder and
its handler is activated while `HOURLY_CLOCK_OUT_REMINDER` stays a permanently
non-executable alias (owner field left at Prompt 12 provenance; the semantic
conflict is recorded in `docs/DECISIONS.md` D-16-H and `docs/SCHEDULER.md` §16);
O2A strict allowlisted structured provenance on every monetary event; O1A typed
`WAGE_FLOOR_PER_HOUR_PAISE` (never derived from the daily floor, consulted only for
reductions, fails closed, never blocks full-wage approval, synthetic test
fixtures); O3A `payable_minutes` from `max(scheduled_start, clock_in)` with early
presence preserved; O4A append-only attendance corrections; O6 durable
occurrence-specific additional-hours authorizations with
`topup:overage:{session}:{authorization}` identity; O7A bounded base minutes with
separately identified additional minutes and preserved overage; O8A one minimal
localized reminder template (en/hi/or) reusing existing templates elsewhere.

Evidence: `tests/unit/test_hourly_state.py` (23), `tests/integration/test_work_hourly.py`
(3, invalid D-1/D-5 assertions corrected), `tests/integration/test_work_hourly_execution.py`
(24, one or more per audit finding, including a real `mokama_app` restricted-role
run plus denied UPDATE/DELETE/TRUNCATE, a real claim/fence/complete auto-approval
cycle, and the zero-due closure of a fully reduced ESCROW session),
`tests/integration/test_work_hourly_cancellation_policy.py` (12: the seven-row §3
matrix plus additional-work principal protection, existing-payout non-duplication,
replay, unresolved clock-out evidence, RECORD_ONLY obligation/declaration and
worker cancellation), `tests/integration/test_work_hourly_handlers.py` (6: hourly
no-show reminder/declare, hourly no-show decision expiry, approval reminder,
proposal expiry, clock-out timer deadlines and the stale-claim fence), and **six** hourly concurrency cases on
independent PostgreSQL transactions (`test_work_hourly_concurrency.py`: manual
vs auto approval, clock-out vs cancellation, settlement confirmation, employer vs
employer cancellation, worker vs employer cancellation, approval vs cancellation).
Daily suites are never cited as hourly lifecycle evidence.

Local gates on the final tree: `ruff check` and `ruff format --check` clean,
strict `mypy` clean (284 source files), `scripts/check_docs.py` (9/9),
docker-config validation, CI-workflow structure validation and `pip-audit` (no
known vulnerabilities) pass; `alembic heads` (`0008_hourly_work_execution`) and
`alembic check` report no autogenerate drift on a schema recreated from scratch.
`make ci-tests` on the committed tree: gate 1 integration **800 passed**, gate 2
unit **609 passed**, gate 3 full suite+coverage **1,409 passed, 0 failed, 0
skipped**, coverage **85.49%** combined line+branch — **89.19%** statement
coverage — over 18,507 measured statements (85% floor retained; repeated runs of
this identical code tree report 85.49–85.51% because greenlet tracing of
post-`await` lines varies by a few lines between runs).

**Coverage reconciliation (the earlier "88.39% → 85.09%" comparison was a metric
mismatch).** The two headline numbers were not the same measurement: 88.39% was
PR #20's *statement* percentage, while 85.09% was this branch's *combined
line+branch* percentage (the number the 85% floor and `--cov-fail-under` use).
Re-measured apples-to-apples on this host with the same command, toolchain and
configuration (`coverage` 7.18.1, `source=["app"]`, `branch=true`,
`concurrency=["thread","greenlet"]`), PR #20 at `11f608e` (its own suite, 1,359
tests) reports **84.62% combined / 88.38% statements over 18,307 statements**,
while this branch reports **85.49% combined / 89.19% statements over 18,507
statements**. Both metrics are higher here and the missed-statement count fell
from 2,127 to 2,001 despite +200 measured statements. Per module (combined
line+branch, PR #20 → this branch): `work/hourly_lifecycle.py` 79.1% → 84.9%,
`work/handlers.py` 62.4% → 78.9%, `payments/cancellation.py` 84.6% → 90.2%,
`work/lifecycle.py` 90.0% → 89.9% (the one module that absorbed new code faster
than tests), `payments/service.py` 78.8% → 80.5%, `payments/settlement.py`
unchanged at 78.3%. Remaining gaps are concentrated in the daily handlers shared
with Prompt 15 and in provider-dispatch failure paths that Prompt 21 owns; the
85% floor, the exclusions and every threshold are unchanged.

These numbers were measured on commit `bed7cc7`; the following head adds exactly
one focused regression for the previously un-evidenced hourly no-show decision
window and changes no application code, and the CI gates re-run in full on it.
No merge, no Prompt 17 work and no real-money movement was enabled; PR #20 stays
open for the owner and is superseded by this branch's single replacement PR.

## Prompt 15 — Per-day work execution (active branch)

Branch `arena/aae02a25-mokama-v1`, based on `924b67bccd30f6524eca58721cee6f8fe97e915a` (merged PR #18, Prompt 14). Migration `0007_work_execution` (sole head) adds `work_days.no_show_declared_at`, due-nonnegative CHECKs, one-pending-wage-proposal partial unique indexes, allowlist-protected nullable job site coordinates with pair/range CHECKs, and (targeted corrections) the `work_finish_requests` mutual early-finish ledger; downgrade refuses while Prompt 15 facts exist. 69 ORM-registered tables. See `docs/WORK_EXECUTION.md` and decisions D-15-01..D-15-08.

Implemented in new `app/modules/work/` (`bootstrap`, `state`, `repository`, `schemas`, `lifecycle`, `service`, `handlers`, `router`), reusing Prompt 12 work rows and the Prompt 14 settlement seams without replacing them: full E4 day state machine; arrival/finish windows (shift −60m) rechecked on request and timer; shared snapshot-policy no-show cutoff `min(start+declare_after, end)` (default 4h, D-15-07) with reminder/declare/refund/−8 Honour and the 24h reopen/cancel decision (expiry auto-reopens future-only; an unresolved NO_SHOW blocks job completion, D-15-01); 12h/22h approval reminders and dispute-blocked auto-approve at +24h with silent-review Honour; wage proposals (reductions fail closed without an authoritative floor and refund the difference on acceptance; bonuses capped, funded via a distinct top-up tranche that never blocks base wage — capture after assignment completion is scoped to approved-day top-ups, D-15-02); PAID only on provider confirmation (ESCROW) or both-side external confirmation (RECORD_ONLY partial→full), with the settings service threaded through the webhook publisher path (D-15-03); exactly-once job completion with completed-work/on-time Honour only for actually paid work; UNFUNDED rolling days block arrival without worker penalty; optional location check storing only rounded distance + within-radius; all 12 Prompt 15 scheduler actions flipped to `implemented` and registered as Mode A handlers (business locks before fence). Part G6 endpoints are registered under `/api/v1` with idempotency keys and live role rechecks; suspended workers retain wage-proposal response access.

Evidence: `tests/unit/test_work_state.py` (9), `tests/integration/test_work_daily.py` (19) and `tests/integration/test_work_api.py` (3) on real PostgreSQL/Redis with the frozen clock, covering the multi-day happy path to PAID, every Prompt 15 timer, no-show decision/expiry/single-day pending, reduction floor paths, bonus cap + top-up-after-PAID, RECORD_ONLY confirmation, UNFUNDED, dispute blocking, location privacy, and the HTTP surface incl. idempotent replay and role fast-fail. Full suite (single pytest run with coverage): **1,270 passed, 0 failed, 0 skipped**, **85.48% coverage** (85% floor). `ruff check`/`ruff format --check` clean (272 files), strict `mypy` clean (272 source files), `scripts/check_docs.py` and docker-config validation pass, `pip-audit` clean (sandbox venv setuptools upgraded to 84.2.1; not a project dependency).

Targeted corrections (same branch, PR #19, after owner review of the acceptance report): the three completeness gaps are closed narrowly, reusing the existing state machine, scheduler, audit, notification and idempotency infrastructure. (1) Mutual early finish (D-15-06): inside `[end − 60m, end)` the worker requests and the employer accepts/rejects via the new `work_finish_requests` ledger (one pending per day, durable identity, party checks under lock); only acceptance starts the approval clock before the scheduled end, silence never completes the day, the ordinary tap at/after the scheduled end supersedes a pending request, and no wage reduction/refund/presence evidence is invented — support adjudication stays Prompt 17. (2) No-show timing (D-15-07): cutoff/reminder resolve from the immutable booking-policy snapshot (`no_show_declare_seconds`/`no_show_reminder_seconds` in the financial terms) through one shared calculation across HTTP, scheduler and Honour; historical snapshots without the fields default deterministically to the previously binding 4h/2h; live-setting changes never reinterpret accepted bookings; no new setting-mutation endpoints. (3) Timer reconciliation (D-15-08): internal batched, cursor-resumable, idempotent operator command (`work/reconcile.py`, dry-run capable) schedules only missing applicable activation timers at original snapshot deadlines for eligible pre-finish shifts, leaving correct timers untouched and surfacing past-due/wrong/terminal cases as review-required without fabricating attendance, fault, confirmation or money movement; `UNFUNDED`/waiting-funding restrictions and terminal history preserved. Migration `0007_work_execution` (still unmerged) gains the finish-request table (69 ORM tables; runtime SELECT/INSERT/UPDATE, no DELETE). Evidence: 25 new tests (6 mutual-early-finish service + 1 HTTP + 1 snapshot end-to-end + 5 reconciliation integration; 4 work-state policy + 8 financial-terms unit), existing finish-timing assertions corrected in place (unilateral finish in the last hour now refuses), enumeration inventories updated (table counts, runtime grants, notification catalogue 45→47). Full local gate on the final tree: integration **723 passed**, unit **586 passed**, full **1,309 passed, 0 failed, 0 skipped** (baseline 1,240 −2 superseded +71 added cumulative), coverage **85.67%** (85% floor; `app/modules/work/` 85.12%, `app/modules/payments/` 78.30% combined). Targeted recheck of the §4 replacement relisting, worker-independent RECORD_ONLY receipts and binding bonus obligations passes unchanged (28-test bundle incl. five-day E2E, bonus scenarios and concurrency races).

Final-acceptance gate (same branch, PR #19): baseline reconciliation re-derived from the v3.1 tree (1,240 = 674 integration + 566 unit; Prompt 15 net +30 = +32 added −2 superseded future-owner parametrized cases) and focused verification of every acceptance area. Demonstrated defects fixed without new tables or scope expansion: no-show reopen now relists only the remaining dates so a replacement can be booked through the real request/booking services (D-15-04, with the live-assignment solicitation gate and rolling funding for `in_progress` assignments); worker-independent external receipts per Part M M4 and settings threading on the capture path (D-15-05); late external declarations on cancelled assignments carrying approved worked days. Fourteen targeted tests added (five-day replacement E2E in both payment modes, bonus scenarios B/C/D/F/G/H, three real-connection concurrency races, worker-receipt acknowledge/contest, restricted `mokama_app` work lifecycle with append-only denial). `make ci-tests` on the acceptance head: integration gate **710 passed**, unit gate **574 passed**, full gate **1,284 passed, 0 failed, 0 skipped**, **85.56% coverage** (85% floor retained; `app/modules/work/` 84.08% and `app/modules/payments/` 78.17% combined line+branch). `make check`, docs and docker validation, migration suites (fresh/populated upgrade, guarded downgrade), and both pip-audit scopes pass locally; remote CI is reported separately by exact SHA on the PR.

Boundaries unchanged: hourly execution is Prompt 16 (hourly timers/proposals stay `not_implemented`); DISPUTED days block approve/auto-approve/completion here and are resolved by Prompt 17; the mock provider remains non-production only.

## Prompt 14 — ESCROW lifecycle (merged PR #18)

Branch `arena/bed2fd44-mokama-v1`, based on `2f05302ba7965d14697a624b1107ce24cccf7d43` (merged PR #17), merged into `main` as PR #18 at `924b67bccd30f6524eca58721cee6f8fe97e915a`. Migration `0006_escrow_lifecycle` adds base-tranche/occurrence identities, distinct P2/P3 ledger phases, capture-scoped P5, payment-inbox fencing and immutable provider attempts; it refuses downgrade when new economic identities or evidence exist. The mock provider remains non-production only; real-provider execution fails closed.

Implemented: full-upfront versus rolling funding; checkout/202 polling; signed capture processing with account/currency/amount/assignment validation; independently recorded and refunded late or mismatched captures; operation-level release/refund capacity, split settlement and stable retry identities; P1/P2/P3/P4/P5 postings; E9 cancellation and compensation from existing funds; optional top-up; funding/hold/stuck/rolling timers; daily mock reconciliation and read-only ledger verification; and super-admin maker/checker thresholds with cumulative assignment amounts and audit. Financial arithmetic is integer paise with explicit half-up rounding. The direct below-threshold action is inserted as executed; a checker is mandatory for threshold/cumulative-gated actions. Financial admin writes require current role and recent TOTP; read-only visibility is available to support/moderator.

F13 payment-side evidence now covers cases 1, 4, 6–10, 12, 14 and 15: checkout/202 polling, capture dedupe, late/mismatch refunds, E9 compensation, split arithmetic and leg retry, simultaneous direct/admin releases, crash recovery, provider outage recovery, and reconciliation. Work HTTP integration was implemented by Prompt 15 on top of these hooks (dispute HTTP remains Prompt 17). `NEUTRAL` is not a monetary split; an administrator must explicitly choose `SPLIT` (including 50/50), and a split never infers Honour fault. Compensation is carved from the existing funded base tranche (same capture and ledger), not funded twice; top-up is a distinct optional tranche and never blocks base wage approval. The 50% after-arrival rule requires employer/admin confirmation or matching location evidence; a raw worker arrival/clock-in or platform auto-confirm marker is not proof of physical presence. P5 records signed gateway fees separately without changing agreed tranche terms or wage capacity; contradictory fee evidence alerts admins without rewriting the original posting. No nonzero fee policy is enabled; CA/provider approval remains a launch gate.

| F13 dependency | Owner | End-to-end status | Required end-to-end test target |
| --- | --- | --- | --- |
| 1: employer approval triggers payout | 15/16 | `IMPLEMENTED` (daily; hourly P16) | `tests/integration/test_work_daily.py::test_happy_path_arrival_autoconfirm_approve_and_paid_completes_once`; hourly target remains P16 |
| 2: 24-hour employer silence auto-releases | 15/16 | `IMPLEMENTED` (daily; hourly P16) | `tests/integration/test_work_daily.py::test_auto_approve_silent_employer_honour_and_release`; hourly target remains P16 |
| 3: dispute favours worker and Honour changes only for employer | 17 | `NOT_IMPLEMENTED` | `tests/integration/test_disputes.py::test_worker_favour_payout_and_explicit_employer_fault` |
| 4: admin 70/30 split through the dispute API | 17 | `NOT_IMPLEMENTED` | `tests/integration/test_disputes.py::test_split_70_30_settles_once` |
| 5: verified worker no-show, refund and future-only reopening | 15/16 | `IMPLEMENTED` (daily; hourly P16) | `tests/integration/test_work_daily.py::test_no_show_reminder_declare_refund_honour_and_reopen_decision` + `test_no_show_decision_expire_auto_reopens_future_dates`; hourly target remains P16 |
| 11: rolling day marked UNFUNDED and work execution skips it | 15/16 | `IMPLEMENTED` (daily) | `tests/integration/test_work_daily.py::test_rolling_unfunded_day_blocks_arrival_without_worker_penalty` |
| 12: accepted wage reduction refunds the difference | 15/16 | `IMPLEMENTED` (daily; hourly P16) | `tests/integration/test_work_daily.py::test_wage_reduction_floor_guards_and_accepted_reduction_settles_reduced`; hourly target remains P16 |
| 13: open dispute hold warning through the real dispute API | 17 | `NOT_IMPLEMENTED` | `tests/integration/test_disputes.py::test_open_dispute_hold_warning_and_extension` |

Evidence: migration suite 52 passed; `make check` passed (Ruff and strict mypy across 262 source files); targeted lifecycle 36 PostgreSQL/mock cases passed, including HTTP 202/200 polling, real concurrent admin/direct releases, crash-after-commit recovery, provider outage recovery, split-leg failure, separate P2 allocation/P3 payout evidence, funding expiry/retry, stuck admin retry and reconciliation mismatches. The corrected boundary unit selection passed 89. The clean base was 1,187 passed / 1 skipped (86.77%); collection comparison found 1,188 baseline and 1,224 current nodes, zero removed baseline IDs and 36 lifecycle additions. The original PR-head `make ci-tests`: **658 integration passed**, **566 unit passed**, **1,224 full-suite tests passed, 0 skipped**, **85.49% coverage** (85% floor). Submission audit regressions additionally pass for both independent release/refund lock races, restricted `mokama_app` lifecycle and denials, P5 signed-fee replay/conflict, verified E9 arrival, current-role/recent-TOTP payment admin auth, and populated downgrade guards. The follow-up audit adds a transaction-local admin-session revocation/recent-TOTP recheck, capture expiry boundary and independent PostgreSQL capture/expiry races, an exact E9 12-hour refund/Honour assertion (superseded by D-14-01), and the missed rolling-cutoff fallback; its focused regression gate passed 18 tests. `make docs-check`, `make docker-validate`, workflow validation, lock consistency and dependency audit also passed; Docker runtime was not executed in Arena.

Owner decision D-14-01 separates E9 compensation from Honour: exactly 12 hours before start gives 25% compensation and no employer Honour; 12h+1s gives full refund/no Honour and 12h−1s gives 25%/−3 Honour. The focused PostgreSQL/mock boundary, earned-wage, independent release/refund race and restricted-runtime gate passed 11 tests. The E9 test confirms requested and provider-confirmed principal conservation and balanced ledger groups; the separate multi-day test confirms that a completed prior day releases its 1,000 paise wage and the unworked day refunds its 1,000 paise. The prior exact head `1ccbf54` had 1,237 full tests passed, 0 skipped, 85.51% coverage; the equality outcome was corrected after the owner decision.

## Prompt 13 — Payment infrastructure and RECORD_ONLY declarations (merged base)

Implemented on `arena/6813430c-mokama-v1` from base `0ade5f238f29fa6a9cc55afbe0dff6c76ed7fef2`.
Migration `0005_payment_integrity` extends Prompt 12's `f1c8d3a65b92` head
without adding tables. It protects payment/declaration identity and lifecycle
transitions, narrows runtime UPDATE grants, revokes DELETE, and refuses downgrade
when payment identity data exists.

The API now has worker payout-account status/start/refresh and payment-history
routes plus signed webhook ingress; authenticated operations use a synthetic
provider only outside production. External payment declarations use
`RECORD_ONLY`: employer confirmation/contest and expiry update evidence and
notifications, never assert provider settlement or trigger money movement.
Prompt 13 does not activate live ESCROW and does not move real money. Provider
acknowledgements remain non-settlement evidence. Prompt 14 is out of scope.

Corrective verification on the local sandbox: chained `make ci-tests` passed with
**621 integration + 555 unit tests**, **1,176 total**, 0 skipped, and **87.07%**
overall coverage (85% floor unchanged). The payment-file selection collects 36
cases (up from 29); one payment-notification integration case runs separately.
The latest evidence includes file-backed synthetic provider recovery after an
injected local persistence failure, PostgreSQL-observed concurrent reservation
lock waits, concurrent RECORD_ONLY declaration/response outcomes, restricted-role
payment lifecycle, actual outbox materialization in en/hi/or, and redaction checks
on emitted errors/logs. The concurrent response regression found and corrected
stale ORM identity-map values after row-lock waits. Python 3.11 GitHub CI remains
unresolved at the prior timeout; bounded verbose/faulthandler and sanitized
PostgreSQL diagnostics are added, and a green exact-head CI run is still required.
No new migration/dependency or live provider integration was introduced. PR #17 has since merged into `main` (it was the base for Prompt 14).

## Prompt 12 — Requests and booking (2026-12-12; merged into this branch's base)

On `arena/d5bd41c9-mokama-v1` (base `0c4f783c`, merged main after Prompt 11):
the complete request/booking capability, built from the existing job service,
state machine, discovery/eligibility contracts, Honour authority, scheduler,
notification catalogue, idempotency context and keyset codec. No new dependency,
no new employment-state framework, no second database or transaction manager.

Exactly five endpoints (`POST /jobs/{id}/requests`, `POST
/jobs/{id}/requests/{rid}/withdraw`, `POST /requests/{id}/accept`, `POST
/requests/{id}/reject`, `GET /me/requests`). Offered terms and the offered
payment mode are captured *once* at creation; acceptance copies them and the DB
trigger keeps them immutable.

Schema: `20261212_f1c8d3a65b92` — +3 columns (`offer_snapshot`, `payment_mode`,
`offer_version`), +4 CHECK constraints (the three move together, so a
half-recorded contract cannot exist), +1 partial index for answered-response
statistics. 67 application tables, single head, `alembic check` clean, downgrade
refuses once any request is accepted or carries an offer.

Capability boundaries held: RECORD_ONLY bookings are confirmed by agreement and
reach `BOOKED`; ESCROW **fails closed** with `owner_prompt: 14` and rolls back
everything, so no active reservation is stranded and no unfunded booking exists.
`FUNDING_WINDOW_EXPIRE`, `FUNDING_REMINDER` and `BOOKING_EXPIRE` remain
unregistered and unscheduled; `BOOKING_EXPIRE`'s relation to the funding window
is documented as unresolved rather than aliased (D-12-10).

Evidence: new suites `tests/unit/test_requests_contracts.py` (42) and
`tests/integration/test_requests_{service,api,scheduler}.py` (38 + 13 + 9) on real
PostgreSQL with independent sessions, real ASGI clients and the real scheduler
claim→fence→complete path. Plus 2 pre-existing unit tests and the migration-head
assertions updated for the new head/edges/catalogue.

**Final merge gate (2026-12-12).** The owner's 19-area acceptance gate found and
corrected three genuine defects — offered terms were complete but not immutable
under the runtime role (D-12-13), a reopened listing could lose its expiry timer
on the second cycle because the generation was hard-coded to `2` (D-12-14), and a
terminal request made its listing unexpirable forever (D-12-15). New evidence:
`test_requests_grants.py` (14), `test_requests_reopen.py` (7), and targeted
additions to the service/scheduler/API suites and `test_migrations.py` (2).
Final totals at review: **1137 passed, 0 skipped, 87.69%**; integration 602,
unit 535; `mypy` clean over the full CI scope (231 files). PR #16 was merged at
`e14a6c22ad5fbf51d9a22fbe586f4b33815d7d2f`; Prompt 13 is being implemented on
the descendant branch described above.


## Prompt 11 — final merge gate (2026-12-11; PR #15 updated, awaiting owner approval)

Acceptance-review corrections on top of the delivered Prompt 11 work. Three
genuine defects were found and fixed, each with a regression that fails against
the previous behaviour:

1. **D-11-15 — same-day eligibility.** The work-start gate was a calendar-date
   comparison (`start_date > today IST`), which hid an OPEN job whose first
   shift was still ahead later the same day. No binding source requires that
   restriction: E12's filter omits any start date; Prompt 10 creation rejects
   only a job whose first shift has begun, in `Asia/Kolkata`; `JOB_EXPIRE` runs
   at the next local midnight. The gate is now the first-shift instant, shared
   by blast eligibility, job-scoped discovery, the feed SQL and interest
   operations, with a parity test asserting SQL and Python admit the same jobs.
2. **D-11-17 — `available_only` default.** Both search routes shipped
   `default=false` while the plan specifies `default=true`.
3. **D-11-16 — batching order dependence.** The batcher read "the current
   activation" from the tail of an `ORDER BY created_at, id` window. Rows in a
   transaction share the clock reading and tie-break on a random UUID, so the
   tail is an arbitrary worker: the employer could be alerted about the wrong
   worker, a fourth individual alert could replace the required summary, or the
   insert could collide on the outbox key and fail the user's request. The
   occurrence is now passed explicitly and the rank uses a set difference.

Evidence added for properties the acceptance review asked for and that were
previously untested: real publisher materialization of
`match_blast_new_job` / `interest_received` / `interest_batch_summary` with
en/hi/or rendering, distinct dedupe keys and replay safety; two
independent-session concurrency regressions (interest IST-day activation quota,
per-worker blast cap) each synchronized on an observed PostgreSQL lock wait; a
guarded-rollback regression proving a failed activation consumes no quota; the
legacy-reconciliation schedule → claim → registered-handler → completion path;
and a worker/employer consent role-scoping regression.

Results: **1010 passed, 0 skipped, 87.81%** (floor 85%), discovery module
**84%**. All static and auxiliary gates re-run clean; see the PR for the
exact-head CI runs.

## Prompt 11 — Discovery and Matching (2026-12-11; PR open, awaiting owner review)

On `arena/e962828e-mokama-v1` (base `5f604e4`, merged PR #14): the complete
Discovery and Matching capability per the approved plan, sections 1–36 and
U-1..U-12. Exactly six endpoints (employer/admin worker search, worker job
feed, interest POST/DELETE, employer interests list) plus the atomic
`MATCH_BLAST` trigger inside the unchanged `POST /api/v1/jobs`. E12 ranking
with the M6 fairness correction (U-1 reliability denominator, pinned 0.7
pincode proximity, deterministic ordering, SQL↔Python parity); three real
Mode A handlers (`MATCH_BLAST`, `AVAILABILITY_EXPIRE`,
`INTEREST_BATCH_SUMMARY`) routed through the declarative visibility registry;
append-only interest accounting with IST-day activation quotas and U-10
10-minute batching; 86400 s availability TTL with supersede/cancel semantics;
candidate privacy allowlist with bidirectional blocks and breakdowns only on
the admin mirror; bounded legacy-job reconciliation that schedules but never
executes.

Schema: migration `20261211_e91f4d0a72c3` — `job_interest_events` +
`ix_honour_events_reliability_window` (+3 further indexes; 67 application
tables, single head, downgrade refuses when populated); five new settings
(worker browsing default-off). Two genuine defects were found by the new §34
tests and fixed (`latest_consent` employer-role hardcoding; empty-shift
`or_()` predicate), documented as D-11-13/14.

Evidence: the complete §34 list as 29 integration tests on real PostgreSQL +
Redis (independent sessions, real ASGI clients, EXPLAIN index proofs,
2-connection-free fence/supersede interleavings); `make ci-tests` green —
**1003 passed (974 baseline preserved + 29), 0 skipped, 87.47% coverage**
(floor 85%), discovery-module coverage 80% (separate); ruff/ruff format/
strict mypy clean; docs MATCHING.md + PERFORMANCE.md + DECISIONS.md
D-11-01..14 + this entry. Merging is not authorised — awaiting owner review.
Prompt 12 must not begin until this PR is reviewed and merged.


## Prompt 10 acceptance-evidence closure (2026-12-11; PR open, awaiting owner review)

Test-only follow-up on `arena/3ed77c52-mokama-v1` (base `eb70e5f`, merged main
after the V3.1 hotfix): 20 targeted regression tests closing the acceptance
evidence gaps identified after the unauthorized self-merge of Prompt 10 PR #12
(the incident is recorded on that PR and is not re-narrated here). No runtime
feature, business rule, dependency or schema change: 66 tables, one Alembic
head `b4d19c73ae62`, `orjson` absent, all 954 pre-existing tests preserved.

What the new evidence proves, per gap: (1) both concurrency interleavings of
employer authority change vs job mutation on real 2-connection PostgreSQL row
locks with explicit sync and documented lock order `users → user_roles →
employer_profiles`; (2) job-code identity at sequence 1,000,000 through the
real `JobService.create` path (`JOB-2027-1000000`, capacity 32, IST year, DB
uniqueness, documented gap-on-rollback) and the permanent legacy-collision
migration regression (upgrade from `a7c3f5e82b41` with `JOB-2025-000042` /
`JOB-2024-000007` / `LEGACY-1` preserved and the sequence seeded above them);
(3) HTTP idempotency expiry against the real store with durable status-event
ids independent of it; (4) activity provenance non-refresh on every read,
failure, no-op and replay path; (5) the start-date deadline staying
authoritative after a substantive edit refreshes the anchor (exact FrozenClock
borders); (6) the `job_missing` / `deadline_superseded` (×3) / `state_moved_on`
safe no-ops through the registered handler (stale-generation supersession
reused, not duplicated); (7) all-or-nothing transactions at the
completion-persistence and notification-intent boundaries (create, expire,
cancel); (8) real OutboxPublisher materialization of `job_cancelled` /
`job_expired` with recipient ownership, typed parameters, localized rendering,
dedupe and no false provider delivery; (9) the whole `JOB_EXPIRE` lifecycle via
the restricted `mokama_app` runtime engine with the ten outbox lifecycle grants
re-verified unchanged; (10) `job_status_events` UPDATE/DELETE/TRUNCATE denied
with originals surviving; (11) log/diagnostic/response confidentiality with
synthetic markers.

Measured (`make ci-tests`, real PostgreSQL 16 + Redis 6.2): **974 passed,
0 skipped** (491 unit, 483 integration), **88.16%** total coverage vs the 85%
floor. Strict mypy, ruff lint+format, docs, Docker, workflow, lockfile and
prod/dev/installed audits all clean. No new runtime defects: every injected
failure behaved exactly per the approved failure contract. Exact test names per
gap and full gate matrix are in the PR description.

## Prompt 10 — Job management (2026-12-11)

Built and tested on `arena/14e08770-mokama-v1`, based on merged main `5572243`
(Prompt 09 PR #11 **MERGED**). Migration `b4d19c73ae62` is the single Alembic
head after `a7c3f5e82b41` and adds **no tables** (66 unchanged): the global
`jobs_code_seq` allocator, `job_status_events.occurrence_key` with a partial
unique index, `jobs.last_activity_at`, `ix_jobs_employer_created` and
`ck_jobs_days_count_matches_span`, plus `USAGE` on the sequence for `mokama_app`
and nothing else.

Delivered: five routes (`POST /jobs`, `GET /jobs/{id}`, `PATCH /jobs/{id}`,
`POST /jobs/{id}/cancel`, `GET /me/jobs`); the one job state machine
(`jobs/state.py`, four owned edges plus declared-and-refused future edges);
allowlist-only role/state masking; durable `JOB-YYYY-NNNNNN` codes; a real
`JOB_EXPIRE` Mode A handler with deadline provenance and safe no-ops;
`JOB_IDLE_EXPIRY_DAYS`; `job_expired` in all three locales (and `job_cancelled`
made origin-aware). Full contract, matrices and limitations: `docs/JOBS.md`.

Measured (real PostgreSQL 16 + Redis 6.2, `make ci-tests` shape):
**947 passed, 0 skipped** (484 unit, 463 integration), **88.11%** total coverage
against the 85% floor. Job module coverage reported without an arbitrary
threshold: `state.py` 100%, `router.py` 96%, `masking.py` 96%,
`schemas.py` 92%, `service.py` 91%, `repository.py` 88%, `expiry.py` 77%.
Strict mypy (app), ruff lint+format and `alembic check` are clean.

Four real defects were found by the new tests and fixed, not worked around:

1. `escrow_tranches` has no `job_id` column — the "money exists" guard was
   unreachable; it now joins through `booking_assignments`, and money is checked
   **before** the assignment so `cancellation_requires_settlement` is reachable.
2. `_record_transition` derived the edge from the already-updated ORM object, so
   cancellation asked for `CANCELLED -> CANCELLED` and was refused by the state
   machine; the leaving state is now passed explicitly.
3. `_supersede_expiry` raised `ActionConflictError` when the current generation
   was already claimed by a worker, and returning early would have left the job
   with **no** expiry timer; it now cancels that generation and schedules the
   next one in the same transaction.
4. The migration's `ck_jobs_days_count_matches_span` literal was double-prefixed
   by the shared naming convention (`ck_jobs_ck_jobs_...`), so it did not match
   the model and `alembic check`/downgrade broke.

Known gaps recorded in `docs/JOBS.md` §12: no matching/feed/request/booking/
funding/work/dispute/moderation endpoints; `cancel_with_settlement` refuses until
Prompt 14; post-booking contact and address disclosure belongs to Prompts 12/14;
`POST /jobs/{id}/cancel` from a worker is an explicit `409`.

## Prompt 09 — Durable scheduler (2026-12-10; **MERGED**, PR #11)

Built and tested on `arena/f011bcdc-mokama-v1`, merged to `main` at
`557224328d500cd138c3ca2f3c87ca7f74c61de8` (PR #11, reviewed head `318022e`).
Prompt 08 is **MERGED** (PR #10); its `run_verification` is the `HONOUR_VERIFY` scheduler handler and
`HONOUR_VERIFY` is now scheduled (03:00 IST) instead of unscheduled.
`HONOUR_APPEAL_OVERDUE` remains a future Prompt 18 timer (manifest entry only).

Delivered: `scheduled_actions` schema + outbox column-grant fix (migration
`a7c3f5e82b41`, evidence on `mokama_outbox_repro`), scheduler lifecycle
service/contracts/manifest/recurrence, six production handlers with the
Mode A/B execution contracts and replay-stable state map, the E11 dispatcher
with heartbeat → `/readyz` required check, SLA timer producers and
cancellation hooks, `scheduler_action_failed` admin alert type, and the §28
test matrix. Full contract and limitations: `docs/SCHEDULER.md`.

Known gaps recorded there: no admin-recipient notification delivery channel
exists yet (audit + templates are the alert surface until Prompt 13); manifest
name reconciliation (§28 canonical vs Part M8 narrative names) lands with
Prompts 11–14; period-based recurring types are declared but not materialized.

## Prompt 08 — Honour Score, event history and appeals (2026-12-10; merge gate complete, PR #10)

Assigned branch: `arena/dc2347d7-mokama-v1`, based on merged main `b9f206f`
(Prompt 07 PR #9 merged at `7668005`). Migration `e4a17c92d5b8` is the single
Alembic head and adds no new tables: three nullable honour provenance columns,
composite same-subject/appeal FKs, one-reversal-per-original uniqueness, the
widened one-optional-scope CHECK and the deferred assignment-party trigger,
plus a downgrade guard over populated rows. The engine lives in
`app/modules/honour/` (events policy catalogue, repository, service, router,
unscheduled verify handler) and registers six endpoints under `/api/v1`.
Registry gains the 15 approved `HONOUR_*` keys (zero-weight fairness keys
locked at 0..0; `HONOUR_ADMIN_ADJUST_MAX` bounded to 10; no HTTP-editable
settings). The `honour_appeal_decided` notification (en/hi/or) covers both
outcomes and any correction in one message; corrections never emit separate
score messages. Full chained `make ci-tests`: 792 passed (453 unit, 339
integration), zero skips, 87.45% coverage vs the 85% floor on real
PostgreSQL 16 + Redis 6.2. Strict mypy (app+scripts+tests), ruff, docs-check,
docker-validate and the dependency audit pass; `alembic check` shows zero
drift and the migration suite (upgrade from prior state, fresh install,
guarded downgrade, restricted grants) is green. `HONOUR_VERIFY` is
UNSCHEDULED — Prompt 09 schedules it; `HONOUR_APPEAL_OVERDUE` is a later
prompt. Synthetic fixtures exercise future producer contracts only and are
never described as live integrations.

Merge gate (2026-12-10): D-08-03 resolved and approved (worker `completed_work`
+5 with the worker `jobs_completed` counter; employer `completed_work`
requested delta 0 with the employer counter only, no score change and no
score-change notification; the separate +3 `employer_on_time` reward keeps its
own eligibility; never an employer +5). Three genuine defects corrected: the
dispute win/loss evidence contract now binds to the decided outcome, malformed
producer evidence raises the validation envelope, and `HONOUR_VERIFY` counts
eventless profiles under the missing-genesis baseline. Focused merge-gate
evidence (25 tests in `tests/integration/test_honour_merge_gate.py`, backup-code
recent-TOTP denial in `tests/integration/test_admin_security.py`) brings the
suite to 818 passed (453 unit / 365 integration, zero skips) at 87.75%
coverage; Honour module 86% separately (events 97%, repository 92%, router
94%, service 80%, verify 92%). Restricted `mokama_app` execution, DB-boundary
reversal constraints, Prompt 07 materialization, the verify detection battery
and confidentiality spot-checks all pass on real PostgreSQL 16 + Redis 6.2.

## Prompt 07 — notifications, delivery and transactional outbox (PR review)

Assigned branch: `arena/2ad00729-mokama-v1`, based on merged Prompt 06
`a716bc35b0acfc3c8dad8b8925300b8e1715c10e`. Implementation adds migration
`1bd7c0ba45f3` (single Alembic head; no new tables), 39 binding notification
types in `en`, `hi`, and `or` (117 required localized entries), five existing
workflow integrations, inbox/preferences, signed pagination and SSE replay,
fenced outbox/delivery workers, fail-closed provider/receipt contracts, and a
database-backed Prompt 06 recovery evidence reader. Hindi/Odia translations
remain unreviewed machine translations. No future business-event producers or
Prompt 08/09 work was added. See `docs/NOTIFICATIONS.md` for endpoint inventory,
processing, retry, privacy and production limitations.

Final local chained validation on Python 3.11.2, PostgreSQL 16.16 and Redis
6.2.14: `make ci-tests` passed 291 integration + 415 unit tests and 706 total
(0 skipped), with 86.69% overall coverage against the preserved 85% floor.
Notification package coverage is 71% (measured separately with
`coverage report --include='app/modules/notifications/*'`). Ruff lint/format,
strict mypy (169 source files), docs, Docker config, lockfile, dependency audit,
workflow syntax, `git diff --check`, Alembic head and drift checks passed.
Prompt 07 regression tests are in `tests/integration/test_notifications.py`,
`tests/integration/test_notifications_concurrency.py`,
`tests/integration/test_notification_stream_ordering.py`,
`tests/integration/test_migrations.py::test_prompt07_upgrade_preserves_legacy_records_without_confirming_delivery`,
and `tests/unit/test_notification_stream_cursor.py`. GitHub Python 3.11/3.12 CI
against PostgreSQL 16/Redis 7 is the merge gate; local Python 3.12, Redis 7,
Docker build and production-provider behavior were not run. Production external
providers and production recovery finalization remain blocked pending approved
provider submission/receipt authentication and identity evidence policy.

## Prompt 06 — admin security and review (2026-12-09; MERGED into main at `a716bc35b0acfc3c8dad8b8925300b8e1715c10e`)

Assigned branch `arena/1a59c153-mokama-v1`; merged Prompt 05 baseline
`4b7bc942bd5b0a0ee16814c40afa308e45f44e02`. Local baseline: 657 tests
(256 integration, 401 unit), zero skips, 86.26% on PostgreSQL 16.16 and Redis
6.2.14. Prompt 06 keeps 66 tables, adds `0008_admin_security`, and uses real DB
and Redis fixtures. See `docs/ADMIN_SECURITY.md` for the permission matrix,
configuration, secret handling, and outstanding production dependencies.
Production recovery finalization and emergency MFA reset are blocked, not
simulated as operational capabilities. Prompt 07 delivery and Prompt 09 timers
are out of scope.

Focused validation: 30 passed across admin auth, maker/checker, settings/audit,
role/document/profile review, the synthetic recovery finalizer, existing OTP
and recovery evidence flows, and guarded migration tests. A real
`mokama_app` connection exercised login, TOTP, step-up, provisioning,
settings function, direct permission denial and rollback on audit failure.
Fresh migration and `alembic check` passed with no ORM drift; the 0007 upgrade
preserves legacy state and the protected downgrade refuses security-state loss.
Ruff, strict mypy, docs/workflow/Docker configuration validators, dependency
lock consistency, and the runtime lock audit passed. Docker execution and
real notice providers were not available locally. Full chained and exact-head
CI results are tracked in the PR checks.

Initial full run: 687 tests passed but the 85% gate failed (82.03%). An
isolated comparison of the same 30 admin tests showed coverage.py losing
async service lines after SQLAlchemy DB awaits without greenlet tracking
(61% vs 89% for the two admin packages). The run configuration now traces
threads and greenlets. No coverage source, branch check, omission, threshold,
or assertion was weakened.

## Prompt 05 — profiles and verification (2026-12-09; MERGED)

Prompt 04 PR #6 is **MERGED** into `main` at the approved baseline
`c725d2e0f80886b5bfc9415d40e45f060661020a`. The assigned branch is
`arena/151c9652-mokama-v1`. Baseline `make ci-tests`: 631 passed (247 integration,
384 unit), zero skips, 88.49% overall. Prompt 05 implementation and new 0007 migration reuse existing records; see
`docs/PROFILE_FILE_VERIFICATION.md` for policy, security boundaries and
production blockers. The prior reviewed PR head
`7b96d8492fbb9a345d980d004eab73fbca3e35c8` passed push and PR CI
(runs `48304588719`, `48304600158`) and the chained local `make ci-tests`:
255 integration, 400 unit, 655 full-suite, zero skips, 86.13% coverage.

Focused final merge-gate inspection found a local storage defect: `O_NOFOLLOW`
protected object basenames but not symlinked parent directories. Directory-fd
relative operations now reject symlinked ancestors; regression tests cover
staging/final escape, partial final objects, real DB final-write/commit
failures, orphan retry and concurrent completion. An existing profile integration test now checks exact
public allowlists and availability immediately before and at the 24-hour cutoff.
Local focused tests passed 24/24; the final chained `make ci-tests` passed
256 integration, 401 unit and 657 full-suite tests, zero skips, with 86.31%
coverage (6,075 statements, 1,224 branches). Ruff/format, full strict mypy
(137 source files), docs/workflow validation, Docker syntax, lock consistency,
locked dependency audit, Alembic head/current/drift and `git diff --check`
passed locally. Exact-final-head push and PR CI are required before
recommending a merge (see PR #7 for the run results). Sole schema head remains `0007_profiles_verification`
(66 ORM tables); no dependency or migration change.
No real S3/MinIO, production malware scanner, notices, SMS, or Docker build
was exercised here. Installed-environment pip/setuptools findings are separate
from the clean locked-runtime `pip_audit -r requirements.lock --strict` result.

## Prompt 03 — reference data (2026-12-08, MERGED; historical record)

Prompt 03 was implemented on `arena/8d593eb4-mokama-v1` and merged as PR #5;
its changes are present at current base `23740c5cc3af8e28fd906ca7a71b8382368ab50d`.
Prompt 02 is also **MERGED** (PR #4). Historical implementation/evidence follows.

- Migration: `0005_reference_data_contract` extends `0004_schema_integrity`. The
  Alembic chain is linear. `alembic check` reports no drift. Tables: 65 ORM tables
  (no new table); columns and constraints change as described in
  `docs/SCHEMA_INVENTORY.md`.
- Settings: 59 registry entries, 58 seeded, 12 public. Derived and env-only keys
  are not stored. Operator values survive reseeding.
- Geography: the importer validates a manifest, checksums and a CSV contract
  before writing. It is proven only against the **synthetic** fixture
  (`tests/fixtures/locations_synthetic/`). **Production Odisha geography is not
  imported, and is incomplete** until a verified LGD export is supplied. See
  `docs/DATA_IMPORT.md`.
- Pincodes are deferred (D3).
- Known inconsistency recorded, not refactored: two `PaymentMode` enums (D-03-15).

Gates are recorded in the Prompt 03 evidence below.

## Prompt 03 — evidence (2026-12-08)

Code is verified at head `cbea8ea` plus the fix commit `6c33125` (both listed under
"Commits" below). The docs commit that carries this text changes no code.

### CI investigation record

- **Historical failure (recorded).** Run 48103296077, on `1f19bce`, failed 10
  migration tests on py3.11 and py3.12: `test_0005_adds_nullable_translations_with_review_status`,
  `test_downgrade_refuses_when_translations_would_be_lost`,
  `test_downgrade_to_base_removes_everything`,
  `test_existing_prompt01_records_survive_prompt02_upgrade`,
  `test_external_codes_are_namespaced_and_digits_only`,
  `test_review_status_check_rejects_a_reviewed_missing_translation`,
  `test_round_trip_is_idempotent`, `test_runtime_role_is_read_only_for_reference_and_settings`,
  `test_settings_key_format_is_enforced`, `test_upgrade_head_on_an_empty_database`.
  CI logs are not retrievable from the sandbox, so the exception text is not on record.
- **Portability defect (confirmed).** The fresh-database fixtures ran `CREATE DATABASE`,
  which needs CREATEDB. ci.yml does not grant that, so the fixtures are now in-place
  resets of one owned DB (`a8450ff`).
- **Reproduction (recorded earlier this session, log not retained).** Under role
  `mokama_ci` (not superuser, no CREATEDB), the same fixtures fail with
  `permission denied to create database`. This shows the defect is real. It does not
  prove the historical CI cause, because the CI service role was a superuser.
- **Current tree under the restricted role (measured this session).** Role
  `mokama_ci`, owned DB `mokama_ci_repro_test`, HEAD `cbea8ea`: `35 passed, 1 failed`.
  The failure is `test_runtime_database_role_is_real_restricted_and_non_owner`:
  `permission denied to alter role`. It needs CREATEROLE with ADMIN on `mokama_app`,
  or SUPERUSER. This is a known limitation of Prompt 02, not a Prompt 03 defect.
- **Current tree as superuser (measured this session).** `36 passed` in the migration
  module against the owned `mokama_migrations_test`.

### Review points

1. **CI record.** Corrected: the cause of the historical failure is **not confirmed**.
   The defect and the reproduction are confirmed, and the correction is confirmed (the
   fixtures no longer need CREATEDB). **PASS (record), cause unconfirmed.**
2. **Settings database failure.** Real PostgreSQL and a real closed-port engine.
   `test_settings_failure_paths.py`, 11 tests pass. A snapshot inside its TTL survives
   an outage. An expired snapshot with the database down raises ServiceUnavailable. A
   gating key never uses the cache. A missing mandatory value fails with
   `reason=missing`. A nullable NULL is not missing. An invalid or out-of-bounds value
   is rejected and never replaced by the default. A Redis outage does not stop
   PostgreSQL reads. Mutants: a silent default on invalid data fails 3 tests; a stale
   snapshot served past its TTL fails 1. **PASS.**
3. **Seed and import concurrency.** **Defect found and fixed.** Both writers read the
   existing rows without a row lock. A reviewed operator translation committed
   mid-run was overwritten with the file text, marked `unreviewed`. The reviewed
   value in the race tests is `OPERATOR-REVIEWED`. Two race tests failed before the
   fix (`test_operator_reviewed_translation_committed_during_seed_is_not_overwritten`,
   `test_operator_reviewed_translation_committed_during_import_is_not_overwritten`).
   The fix (`6c33125`) reads under `FOR UPDATE` after the advisory lock. All 7
   concurrency tests now pass. **PASS after fix.**
4. **Production synthetic refusal.** `--allow-synthetic` with `APP_ENV=prod` prints
   `--allow-synthetic is refused in prod` and returns `EXIT_USAGE` (2). The test asserts
   the reason and that no engine, session, Redis client or unit of work is opened. The
   loader refuses an unflagged synthetic dataset before any unit of work opens. Each
   guard was removed in turn, and its test failed (1 failure each). **PASS.**
5. **Reference API.** Inactive trades and categories are excluded. Order is
   `sort_order`, then `name_en`, then `id`, checked against an SQL-computed order. The
   Hindi and Odia fallback is exact, with `is_fallback` set only when a translation is
   missing. Dropping `sort_order` from the trades query fails 2 tests. **PASS.**
6. **Migration 0005 and grants.** Measured with the runtime grant matrix over every
   public table and seven privileges. Between 0004 and head exactly the six read-only
   tables (five reference tables and `settings`) lose INSERT, UPDATE and DELETE, 18
   entries. Nothing is added and SELECT is unchanged. TRUNCATE is absent at head. The
   downgrade restores the 0004 matrix exactly. A data-bearing downgrade keeps every
   representable record, and the round trip does not invent `reviewed`. A row the
   0004 schema cannot hold (a NULL translation, or an inactive state) refuses the
   downgrade, the schema stays at head, and no row is lost. Mutants: leaving `settings`
   writable fails the matrix test; removing the inactive-row guard fails the refusal
   test. Both sources were restored and match HEAD. Only `0005` was added. No historical
   migration changed. **PASS.**
7. **Consistency.** Production geography is marked incomplete (DATA_IMPORT, HANDOVER,
   this file). The synthetic fixture uses codes `9001`, `90011`, `900111` and `XA`, and
   names prefixed `Synthetic`. Its manifest has `"synthetic": true` and source name
   `SYNTHETIC TEST FIXTURE - not an official source`. The seed and importer store
   `unreviewed` for any present translation and `missing` for NULL. Only the
   preservation path reads `reviewed`. No application code writes it. The registry has
   59 entries, of which 58 are seeded and 12 are public. None of the 59 keys collides
   with a `Settings` field. `WORKER_IMPLEMENTED = False` in `app/workers/arq_app.py`.
   D-03-15 records the two `PaymentMode` enums, left unrefactored. **PASS, with the
   residual limitations below.**
8. **Provider limit and escrow.** `PROVIDER_MAX_HOLD_DAYS` is nullable, gating, owned by
   Prompt 13, default NULL. No code outside the registry reads it. The rule that ESCROW
   must reject a NULL provider limit is **not enforced yet**. This is a launch
   dependency for Prompts 13 and 14, not a Prompt 03 defect, because no ESCROW
   enablement path exists in this repository. **NOT ENFORCED YET (launch dependency).**

### Local gates (measured on `cbea8ea`, PostgreSQL 16.16, Redis 6.2.14, Python 3.11.2)

- Full suite: **609 passed, 0 skipped**. Of these, 234 carry the `integration` marker and
  375 do not. Coverage **93.04%** against the 85% floor (`--cov-fail-under=85`).
- `ruff check` and `ruff format --check` on `app tests scripts`: pass.
- `mypy` (`python -m mypy`, CI's declared scope): no issues in 114 source files.
- `check_docs`: 9 of 9 pass. `validate_docker_config`: pass (no Docker here).
  `build_lock --check`: pass. `check_test_environment --require-services`: pass.
- `assert_service_versions --expect-redis-major 6`: pass.
  `assert_service_versions --expect-redis-major 7`: **fails here** (Redis 6.2.14). CI
  sets major 7. The Redis 7 gate is verified by CI only.
- `alembic check`: no new upgrade operations. `alembic current`: `0005_reference_data_contract (head)`.
- **Python 3.12 is not installed here.** It is verified by CI only.

### Seed and import (back-to-back reruns, `mokama_test`, earlier this session)

- Seed, runs 1 and 2: 0 inserted and 0 updated on trades, categories and settings.
- Import of the synthetic fixture with `--allow-synthetic`, runs 1 and 2: 0 inserted and
  0 updated. Exit 0 on each.
- The MD5 of every ID in the five reference tables and of the settings keys is identical
  before and after the reruns (SQL `md5`, not Python `hash`).
- Refusals: an import without `--allow-synthetic` exits 1. A missing dataset exits 1.

### Commits

- `6c33125` fix(reference): `FOR UPDATE` on the existing-row read (seed and importer).
- `cbea8ea` test(prompt03): failure paths, API ordering, migration grants, production refusal.
- Docs commit: this section, and the HANDOVER update.

### Residual limitations and launch dependencies

- **Production Odisha geography is incomplete.** No verified LGD export is in the
  repository, so none was imported, and no code was invented.
- **Odia names are NULL** on all 15 seeded trades and all 10 seeded employer categories.
  **Hindi names are NULL** on all 10 employer categories. Per the 0005 downgrade guard
  (code-read, not run against seeded data here), any NULL translation refuses a downgrade
  to 0004 until these are supplied.
- `PROVIDER_MAX_HOLD_DAYS` NULL rejection for ESCROW: Prompts 13 and 14.
- Two `PaymentMode` enums remain (D-03-15).
- Pincodes are deferred (D3).
- `test_runtime_database_role_is_real_restricted_and_non_owner` needs SUPERUSER, or
  CREATEROLE with ADMIN on `mokama_app`.
- Redis 7 and Python 3.12 are verified by CI only, not locally.

## Prompt 02 — schema, migrations and CI failure correction (2026-12-08, merged)

Historical record. Implementation was on `arena/64ab8f70-mokama-v1`; PR #4 is now
MERGED. Prompt 01 remains the immutable migration ancestor.

- Confirmed original CI root cause was a test URL rendering bug: `str(SQLAlchemy
  URL)` masks the password by default (`***`). The sandbox's trust-auth PostgreSQL
  accepted it; GitHub password-auth rejected it in
  `test_runtime_database_role_is_real_restricted_and_non_owner`. A fresh local
  SCRAM-auth PostgreSQL reproduced `InvalidPasswordError`; passing the `URL`
  object directly fixes it and the restricted-role authentication test now passes.
- CI diagnostics expose only safe test names/type/line and an allowlisted runtime
  role stage; no assertion bodies, connection strings or credentials. The exact
  test failure is now identifiable through GitHub check annotations despite
  inaccessible log downloads.
- Fresh isolated cluster: PostgreSQL 16.16, Redis 7.2.7; `mokama_test` and
  dedicated destructive `mokama_migrations_test` owned by `mokama`, with all four
  extensions. Host password auth uses SCRAM. A fresh first migration created
  `mokama_app` with restricted flags; authenticated login, effective grants and
  denial of protected DML/DDL passed. Downgrade preserves the cluster-wide role.
- ORM registry and migrated database inventory: 65 tables (64 Prompt 02 + Prompt
  01 `idempotency_keys`). Linear head `0004_schema_integrity`; fresh upgrade,
  upgrade from 0001 with record preservation, downgrade/re-upgrade, explicit
  special-constraint tests and `alembic check` pass.
- Mandatory gates: **157 integration + 290 unit = 447 passed, 0 skipped**;
  full coverage **94.16%** (85% floor). Includes reservation overlap/adjacency,
  inactive rows, cross-entity FK and nullable-scope uniqueness, durable operation
  key behavior after HTTP-key expiry, and financial-ledger lock/posting tests.
- Ruff/format, full strict mypy, all 9 documentation checks, CI/Docker config,
  lockfile consistency and `pip-audit -r requirements.lock --strict` pass.
  Docker build/runtime and native Python 3.12 remain NOT RUN in Arena.
- CI investigation: push run `48082122175` failed both Python matrix integration
  gates at `test_unbalanced_posted_ledger_group_fails_at_commit`, while audit and
  workflow syntax passed. PR run `48082136103` on the same exact SHA
  `dd01f184feb64b9eb6d4d0875b2863f768f3f93d` passed both complete matrix jobs,
  dependency audit, and workflow syntax. The earlier failure did not reproduce
  in the CI-equivalent dedicated migration database (migration module: 25 passed)
  or local `make ci-tests`; the cause is unconfirmed and no test/protection was
  weakened. CI_VERIFIED on that SHA. No production migration; payment service
  behavior and nightly ledger verification remain deferred.

Status options: PLANNED / IN_PROGRESS / IMPLEMENTED / SANDBOX_VERIFIED / CI_VERIFIED / REVIEWED / MERGED / STAGING_VERIFIED / BLOCKED. Historical rows retain Prompt 00/01 evidence; Prompt 02 current state is recorded above.

| Prompt | Module | Status | Evidence |
|---|---|---|---|
| 00 | Project bootstrap | CI_VERIFIED | PR #2 (open, awaiting owner review); branch `arena/73cd857f-mokama-v1`; base `fe05e299`. CI run 48018653166 (**pull_request**): all 4 jobs success — py3.11, py3.12, dependency audit, workflow syntax. Local: 116 pytest passed, ruff/ruff-format/mypy clean, `/healthz` 200 / `/readyz` 200 (live) / 503 (dependency down), PostgreSQL 16.16, Redis 6.2.14, 4/4 extensions, pip-audit clean. Docker build NOT RUN. No migration. |
| 01 | Core platform | CI_VERIFIED | PR #3 left open and unmerged by the agent; see Prompt 01 evidence below. |
| 02 | Database schema and migrations | MERGED | PR #4 **MERGED** into `main` at merge commit `5cbc8ce`; P02 head `8ee30f4a69a17a3db5d885b3f71147dd15118f5e` per PR metadata. Verified in its own run: PR run 48082136103 passed all 4 required jobs; local `make ci-tests` 447 passed, 0 skipped, 94.16%. The local clone is shallow, so ancestry was not re-checked locally. Reconciling the list and view timestamps is not required for this status. |
| 03 | Reference data | MERGED | Branch `arena/8d593eb4-mokama-v1`, base `5cbc8ce`. Migration `0005_reference_data_contract` (head). Settings registry, cache and invalidation, seed, LGD importer (synthetic-validated only), six `/api/v1/ref` endpoints. Production geography **incomplete**: no verified LGD data is in the repository. See the Prompt 03 section and `docs/DECISIONS.md` D-03-01 to D-03-15. |
| 04 | Authentication (workers and employers) | MERGED | PR #6, baseline `c725d2e0` (631 tests, zero skips). |
| 05 | Profiles, files, consents, review submission | MERGED | PR #7; reviewed `da48f4cdab281ef2a303e73620dacd408841215e`; merged `4b7bc942bd5b0a0ee16814c40afa308e45f44e02`, identical trees. |
| 06 | Admin authentication, roles, approvals, audit log, settings | IMPLEMENTED | `0008_admin_security`; see Prompt 06 section and `docs/ADMIN_SECURITY.md`. |
| 07 | Notifications | PLANNED | — |
| 08 | Honour engine | PLANNED | — |
| 09 | Scheduler (deadline engine) | PLANNED | — |
| 10 | Jobs | PLANNED | — |
| 11 | Discovery, ranking, match blasts, job feed | PLANNED | — |
| 12 | Job requests and booking steps | IMPLEMENTED | Branch `arena/d5bd41c9-mokama-v1`, base `0c4f783c`. Migration `20261212_f1c8d3a65b92` (single head, 67 tables). Five endpoints; RECORD_ONLY booking; ESCROW acceptance fails closed (`owner_prompt: 14`); real `REQUEST_EXPIRE` handler; offered-terms provenance + immutability; answered-response statistics; blocking; authorized contact disclosure at booked/in_progress only. See the Prompt 12 section and DECISIONS D-12-01..12. |
| 13 | Payments core (ledger, provider interface, mock provider, webhooks) | MERGED | PR #17 merged into `main` (base of Prompt 14). Payment API, signed webhook inbox, column-scoped integrity migration, RECORD_ONLY declaration lifecycle. No live ESCROW or real-money movement. |
| 14 | Escrow flows (fund, release, refund, compensation, top-up, reconciliation) | MERGED | PR #18 merged into `main` at `924b67bc`. Migration `0006_escrow_lifecycle`; see Prompt 14 section. |
| 15 | Per-day work execution | IMPLEMENTED | Branch `arena/aae02a25-mokama-v1` (PR pending). Migration `0007_work_execution`; see Prompt 15 section and `docs/WORK_EXECUTION.md`. |
| 16 | Hourly work execution | IMPLEMENTED | Branch `arena/568ec0a0-mokama-v1` (PR #20). Migration `0008_hourly_work_execution`; see the Prompt 16 section, `docs/WORK_EXECUTION.md` and decisions D-16-A..H. |
| 17 | Disputes | IMPLEMENTED | Branch `arena/3a7a3498-mokama-v1`. Migration `0009_dispute_adjudication`; see the Prompt 17 section above and decisions D-17-A..I. |
| 18 | Admin console APIs | IMPLEMENTED | Branch `arena/ddc9146c-mokama-v1` (PR #23). Migrations `0010_admin_ops` + `0011_safety_report_urgency`; see the Prompt 18 section above and decisions D-18-A..I. Full gate: 992 integration / 626 unit / 1,618 passed (all 1,602 prior outcomes preserved). |
| 19 | AI module | PLANNED | — |
| 20 | Privacy, consent enforcement, data lifecycle | PLANNED | — |
| 21 | Real payment provider adapter | PLANNED | — |
| 22 | Hardening, performance and observability | PLANNED | — |
| 23 | Deployment, CI/CD, runbooks | PLANNED | — |
| 24 | Final audit | PLANNED | — |

---

## Prompt 00 — evidence detail (2026-12-08, Arena sandbox)

Environment: Python 3.11.2, Linux x86_64, 2 vCPU, PostgreSQL 16.16 (npm embedded),
Redis 6.2.14 (redislite). No Docker.

### Repository verification (STEP 1) — PASS

```text
git rev-parse HEAD         -> fe05e2991377d7769c2587d69415c38841f40911
git rev-parse origin/main  -> fe05e2991377d7769c2587d69415c38841f40911
git branch --show-current  -> arena/73cd857f-mokama-v1
git status --short         -> (clean)
```

All required V3.1 files present (`README_FIRST.md`, `AGENTS.md`, `CLAUDE.md`,
`docs/MASTER_CONTEXT.md`, `CAPABILITY_REPORT.md`, `PREFLIGHT.md`, `SANDBOX.md`,
`SESSION_TEMPLATE.md`, `DECISIONS.md`, `PROGRESS.md`, `HANDOVER.md`,
`guide/PART_M_v3_contracts.md`, `guide/PART_C_architecture.md`,
`prompts/PROMPT_00.md`, 25 prompt files, 13 guide parts).

### Sandbox services (STEP 3) — PASS

```text
$ bash scripts/sandbox_services.sh start
postgres: running on 127.0.0.1:5432 (databases: mokama_dev, mokama_test)
redis: PONG on 127.0.0.1:6379

$ bash scripts/sandbox_services.sh status
pg_ctl: server is running (PID: 1489)
PONG

$ bash scripts/sandbox_services.sh verify
PostgreSQL server_version_num=160016
mokama_dev: four extensions present
mokama_test: four extensions present
redis_version:6.2.14
Redis round trip and DB isolation passed.
```

The supplied script worked unchanged (no fix required).

### Test-environment gate (STEP 3) — PASS

```text
$ python scripts/check_test_environment.py --require-services
PASS isolated test database: mokama_test
PASS isolated Redis namespace: db 1
PASS postgres: PostgreSQL 16.16, 4/4 extensions
PASS redis: Redis 6.2.14 db=1
test environment ready
```

Negative cases also verified (`exit=1` both times, development targets refused):

```text
DATABASE_URL=<DEV_DATABASE_URL> python scripts/check_test_environment.py
FAIL database 'mokama_dev' is not a test database; refusing a destructive test operation

REDIS_URL=<DEV_REDIS_URL> python scripts/check_test_environment.py
FAIL Redis database index 0 is not a test namespace; allowed: [1]
```

### API liveness / readiness against a real process (STEP 5) — PASS / FAIL-as-expected

```text
$ uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8011
$ curl /healthz
{"status":"ok","service":"MoKama API","version":"0.1.0","app_env":"dev",
 "request_id":"f9054c425f0948349c3279bb330689ab"}            HTTP=200

$ curl /readyz
{"status":"ok", ... "checks":{"database":{"status":"ok","detail":"PostgreSQL 16 reachable,
 "latency_ms":19.0},"redis":{"status":"ok","detail":"Redis 6.2.14 reachable","latency_ms":1.0}},
 "background":{"worker":{"status":"not_implemented",...},"scheduler":{"status":"not_implemented",...},
 "outbox_publisher":{"status":"not_implemented",...}}}        HTTP=200

$ curl /nope
{"error":{"code":"NOT_FOUND","message":"Not Found","details":{},
 "request_id":"5ce12f0d0b304aa0a7c694f3fa6a267e"}}            HTTP=404

# second instance started with REDIS_URL pointing at a closed port 6399
$ curl /healthz  -> HTTP=200   (liveness unaffected by dependency loss)
$ curl /readyz   -> HTTP=503   (readiness reported the outage)
```

### Automated checks (STEP 5)

| Check | Result | Command output |
|---|---|---|
| pytest | **PASS** | `84 passed in 2.13s` |
| coverage | **PASS** | `TOTAL 88.75%` (600 statements, 62 missed; 102 branches, 11 missed); floor `--cov-fail-under=85` enforced |
| ruff check | **PASS** | `All checks passed!` |
| ruff format --check | **PASS** | `56 files already formatted` |
| mypy app | **PASS** | `Success: no issues found in 40 source files` |
| docs consistency | **PASS** | `All 9 documentation checks passed.` |
| docker config consistency | **PASS** | `Docker configuration is syntactically consistent.` |
| CI workflow structure | **PASS** | `CI workflow structure is valid.` |
| lockfile currency | **PASS** | `build_lock.py --check` exit 0 |
| pip-audit (runtime lock) | **PASS** | `No known vulnerabilities found` |
| pip-audit (dev lock) | **PASS** | `No known vulnerabilities found` |
| alembic upgrade head | **PASS (no-op)** | exit 0; no revision exists yet (schema is Prompt 02) |
| Docker build / compose up | **NOT RUN** | Docker is not installed in Arena |
| GitHub Actions green | **NOT RUN** | workflow pushed with the PR; run not observed in this session |

### Test inventory (116)

| File | Tests | What it proves |
|---|---:|---|
| `tests/unit/test_config_safeguards.py` | 38 | MOCK, default/short secrets, missing JWT secrets, wildcard CORS, test phone numbers and local storage are refused in prod; all problems reported together; secrets never echoed; dev/test unaffected |
| `tests/unit/test_test_guards.py` | 21 | only test-shaped databases and Redis db 1 are accepted; `mokama_dev`, `postgres`, prod URLs refused; credentials never leaked in guard errors |
| `tests/integration/test_health_endpoints.py` | 17 | `/healthz` 200 with everything down; `/readyz` 200 healthy, 503 for db down / redis down / both down / blackholed host; background = `not_implemented`; extensions required; request-id handling; error envelope; OpenAPI |
| `tests/unit/test_worker_placeholders.py` | 7 | ARQ registers no functions; scheduler and outbox refuse to run; `describe()` agrees with `/readyz` |
| `tests/unit/test_project_checks.py` | 11 |
| `tests/unit/test_redaction.py` | 19 | DSN credentials, labelled secrets, private IPs, loopback-on-dynamic-port, single-line/bounded output, never raises |
| `tests/integration/test_suite_execution.py` | 3 | meta-tests: required env present, PostgreSQL 16 + 4 extensions, Redis 6.2/7 in the test namespace — **fail** rather than skip | docs/Docker/CI validators pass; locks pinned, current, free of sandbox tooling; `.env` untracked; `CAPABILITY_REPORT.md` unmodified |

### Test-environment independence (found by CI, fixed)

The first CI run failed in this step because
`test_production_rejects_default_app_secret_used_by_dev_defaults` read the *ambient*
environment (`Settings()`) to discover the shipped default secret; CI exports
`APP_SECRET`, so the test saw a rotated value and could not fail as intended.
That was a genuine test defect, not an environment problem. Fixed by promoting the
shipped defaults to named constants (`DEV_DEFAULT_APP_SECRET`,
`DEV_DEFAULT_OTP_HMAC_SECRET`) that both the validator and the tests reference.
Verified afterwards in three environments: plain sandbox env, CI-like env
(`APP_ENV=test` with CI secrets exported) and no-services env
(`69 passed, 13 skipped`, integration tests skip rather than fail).

### CI round 2 (lockfile currency on the 3.12 leg) — fixed

`py3.11` went green. `py3.12` failed at **Lockfiles are current**:
`build_lock.py --check` required the lock header to name the *running*
interpreter, but one lockfile is generated on 3.11 and installed on both matrix
legs by design. The check now accepts any interpreter in `SUPPORTED_PYTHONS`
(3.11, 3.12) and refuses anything outside it, and two tests pin that behaviour
(including a simulated 3.12 run and an unsupported-target rejection). CI run
logs for the failing leg were only partly readable because the log blob host is
outside this sandbox's network allowlist; the failing step was identified from
the job's step list and job annotations instead.

### CI result — final SHA `b7346ac` — GREEN

```text
$ gh api .../actions/runs/48045344284   (pull_request)
  success  dependency audit
  success  py3.11 / lint+types+tests
  success  py3.12 / lint+types+tests
  success  workflow syntax

$ gh api .../actions/runs/48045333560   (push, same SHA)
  success  py3.11 / lint+types+tests
  success  py3.12 / lint+types+tests
  success  workflow syntax
  success  dependency audit
```

A third red run (`5931c13`, py3.11 only, integration gate) was **intermittent**:
the commit touched documentation only. The jobs API shows every leg on its own
runner (`runner_id` differs), so cross-job contention was not the cause; the
failure reproduced zero times in 15 consecutive local gate runs. The remaining
in-job hazard was found and removed: both rate-limit modules called `FLUSHDB` on
the shared Redis db 1, which deletes counters belonging to any other process using
that namespace. Isolation is now per-test unique key namespaces with no flush.
Gate sequence run twice back to back after the change: 279 unit, 418 passed / 2
skipped, coverage 91.24% both times, and again as a non-superuser.

`CI_VERIFIED` means the gates executed on
GitHub, not that staging or production behaviour was exercised.

### Pre-merge review (2026-12-08) — 5 defects found and fixed

| # | Defect | Severity | Fix |
|---|---|---|---|
| 1 | `/readyz` returned internal host:port from driver errors (unauthenticated endpoint) | High | `app/core/redaction.py`; wired into db + redis probes |
| 2 | `ALLOWED_ORIGINS=[" * "]` bypassed the production wildcard check (direct-construction path) | Medium | normalise before comparing; `_split_csv` normalises lists |
| 3 | `-m unit` never selected integration files, so an all-skipped run passed | High | marker by directory + `integration_guard` meta-tests that fail instead of skipping + CI gates |
| 4 | No coverage floor; a shrunk suite could pass | Medium | `--cov-fail-under=85` in CI and make |
| 5 | `app_client_app` fixture was an unused async generator | Low | plain fixture returning the app |

Tests added: 14 redaction, 7 config-safeguard (wildcard/casing/env path),
3 integration-execution guards, 3 health (500 envelope body, topology,
connection-error path). Totals: 84 -> 116 tests; integration 14 -> 20.

Two of the defects (1 and 3) were **not detectable by the original suite** — the
review added the coverage that would have caught them.

### Future test ownership

- Scheduler heartbeat and its readiness wiring: **Prompt 09**.
- Full Part C5 configuration matrix and `app/core` platform modules: **Prompt 01**.
- Migration on empty + previous-version upgrade: **Prompt 02**.
- Real MinIO contract test: **Prompt 23** (CI/staging, not Arena).
- `docker build` + `compose up`: **owner machine or CI**; must not be marked verified in Arena.

## Prompt 01 — Core platform (2026-12-08, Arena sandbox)

Branch `arena/73cd857f-mokama-v1`, base `288b1d9`. Scope: `app/core/*` plus the
shared test foundation. **No** business logic, business table or business
endpoint.

### Preflight — PASS
`origin/main` = `288b1d9` (Prompt 00 merge) is an ancestor of the branch;
reviewed head `14cb54f`; tree clean at start. PostgreSQL 16.16 and Redis 6.2.14
up via `scripts/sandbox_services.sh`.

### Gate matrix

| Gate | Command | Result |
|---|---|---|
| Fixtures/types | `ruff check app tests scripts` | **PASS** |
| Formatting | `ruff format --check app tests scripts` | **PASS** (80 files) |
| Strict typing | `mypy` — declared scope, and now the *enforced* scope in CI too | **PASS** (81 files) |
| Typing (CI form) | `mypy app` | **PASS** (50 files) |
| Integration gate | `pytest -m integration` | **PASS** |
| Unit gate | `pytest -m unit` | **PASS** |
| Full + coverage | `pytest --cov=app --cov-fail-under=85` | **PASS — 91.04%** |
| Migration upgrade | `alembic upgrade head` on empty DB | **PASS** |
| Migration downgrade | `alembic downgrade base` | **PASS** (schema fully removed) |
| Migration drift | `alembic check` | **PASS** (no pending changes) |
| Dependency audit | `pip-audit -r requirements.lock` | **PASS** (no known vulns) |
| Docs consistency | `scripts/check_docs.py` | **PASS** (9 checks) |
| CI workflow shape | `scripts/validate_ci_workflow.py` | **PASS** |
| Docker config shape | `scripts/validate_docker_config.py` | **PASS** (syntax only) |
| GitHub CI (push + pull_request) | `gh api .../actions/runs` | **PASS — 8/8 jobs** on `d0e19f3` |
| `docker build` / `compose up` | — | **NOT RUN** (no Docker in Arena) |
| Production deployment | — | **NOT VERIFIED** |

### Test inventory — 418 passed, 2 skipped (after pre-merge audit)

| Suite | Tests | Covers |
|---|---|---|
| `tests/unit/test_config_c5.py` | 45 | all 37 C5 variables, production guards |
| `tests/unit/test_config_safeguards.py` | 22 | Prompt 00 safeguards (preserved) |
| `tests/unit/test_errors_envelope.py` | 31 | envelope shape, no secret leakage |
| `tests/unit/test_i18n.py` | 25 | en/hi/or key parity, no human-review claim |
| `tests/unit/test_clock_pagination_security.py` | 53 | clock, cursors, Argon2id, randomness |
| `tests/unit/test_log_masking.py` | 21 | nested redaction incl. exception payloads |
| `tests/unit/test_redaction.py` | 19 | DSN/URL/PII masking (Prompt 00) |
| `tests/integration/test_uow_postgres.py` | 22 | transaction semantics on real PostgreSQL |
| `tests/integration/test_idempotency_postgres.py` | 33 | reservation, fencing, replay, crashes |
| `tests/integration/test_ratelimit_redis.py` | 18 | sliding window, concurrency, outage |
| `tests/integration/test_ratelimit_dependency.py` | 9 | FastAPI dependency path, headers, 503 |
| `tests/integration/test_error_handlers.py` | 24 | every handler stamps `X-Request-ID` |
| `tests/integration/test_migrations.py` | 11 | upgrade/downgrade/drift/constraints |
| `tests/integration/test_durable_key_contract.py` | 2 skipped | `future_contract` (Prompt 02/13 tables) |
| remaining Prompt 00 suites | 64 | unchanged |

The 2 skips are deliberate and registered: they can only run once Prompt 02 and
Prompt 13 create the operation tables.

### Concurrency and crash evidence

- **Idempotency:** two simultaneous `reserve` calls on the same key produce one
  `ACQUIRED` and one `IN_PROGRESS`; the loser cannot complete; a reclaimed
  reservation rejects the stale owner's `complete`/`release`; a crash after
  reservation is recoverable by lease expiry; replay returns the stored body with
  `Set-Cookie` stripped.
- **Rate limiting:** 20 parallel requests against a limit of 5 admit exactly 5;
  boundary test yields T,T,T,F with `Remaining` 2,1,0,0 and `Retry-After` 60; a
  dead Redis (port 6399) yields 503 `RATE_LIMIT_UNAVAILABLE` on a fail-closed
  policy and degrades only on `public_read` when both settings opt out.
- **Uniqueness:** `test_counter_grows_with_each_request` pins the regression where
  a fixed ZSET member made the limit never fire.

### Order independence

The full suite was run three times in different file orders (default; migrations
last; migrations first) → **418 passed, 2 skipped** every time. This caught a
real leak: a test-only scratch table was created but never dropped, which broke
the migration tests whenever they ran afterwards. It is now fixture-scoped.

### CI result — PY3.11 + PY3.12 GREEN (final SHA `d0e19f3`)

```text
$ gh api repos/AJBiswojit/mokama-v1/actions/runs/48034953335
ci | completed | success | sha=d0e19f3 | event=pull_request
  success  dependency audit
  success  workflow syntax
  success  py3.11 / lint+types+tests
  success  py3.12 / lint+types+tests

$ .../actions/runs/48034921446   (same SHA, push event)  -> success, same four jobs
```

`CI_VERIFIED` means the gates executed on GitHub for `d0e19f3`; it does not mean
staging or production behaviour was exercised. Log and artifact *blobs* remain
unreachable from this sandbox's allowlist, so the conclusions come from the
runs/jobs API rather than the raw logs.

### Security findings

| # | Finding | Severity | Status |
|---|---|---|---|
| 1 | `dict_tracebacks` logged frame **locals** (plaintext secrets, tokens) | High | **Fixed** — scrubbed from the event |
| 2 | stdlib-formatted messages (`... password hunter2`) bypassed key masking | High | **Fixed** — inline label scrub |
| 3 | Rate limiter never fired (fixed ZSET member) | High | **Fixed** + regression test |
| 4 | Unhandled 500 had an empty `request_id`; body/header could disagree | Medium | **Fixed** — scope-pinned id |
| 5 | A test leaked a scratch table into the schema | Low | **Fixed** — fixture-scoped |

Not fixed here (out of scope, recorded for later prompts): Hindi/Odia catalogue
strings are machine-generated and **not** human-reviewed; payment webhooks and
durable financial recovery must not rely on Redis rate limiting alone (Prompts
13–14); `docker build`/`compose up` and a real MinIO contract test remain
unverified in Arena.

### Remaining limitations

- `app/db/migrations/env.py` is excluded from coverage: Alembic runs it in a
  subprocess and pytest can never import it. The migrations themselves are
  covered by `tests/integration/test_migrations.py`.
- Redis 7 compatibility is by code inspection and Lua API choice; only Redis
  6.2.14 is available in this sandbox.
- Python 3.12 is exercised by CI, not in this sandbox (3.11.2).


## Prompt 01 — pre-merge audit (2026-12-08)

Adversarial review of PR #3 against real PostgreSQL 16.16 and Redis 6.2.14.
Status: the implementation was accepted provisionally; this pass looked for what
the suite was **not** testing.

### Defects found and corrected — 5

| # | Severity | Defect | Evidence |
|---|---|---|---|
| 1 | **Critical** | `client_ip` trusted the left-most `X-Forwarded-For` unconditionally | 12/12 requests admitted against a limit of 5 (OTP, fail-closed) |
| 2 | **High** | Committed 4xx stored and replayed; validation error bricked the key | `first 400 -> retry 400`, then after the fix `retry 201` |
| 3 | **High** | `wait_for_completion` reclaimed without committing; false `IDEMPOTENCY_IN_PROGRESS` | abandoned reservation → 409 despite no active owner |
| 4 | **Medium** | Client `X-Request-ID: <script>alert(1)</script>` reflected into header, logs and body | echoed verbatim before the fix; replaced after |
| 5 | **Medium** | CI ran `mypy app` while config declared `app, scripts, tests` | 25 errors outside `app/` were unenforced |

Two further correctness gaps were closed as required behaviour rather than bugs:
cursors can now bind a caller, and "commit exactly once" is asserted by counting
SQLAlchemy `commit` events (state-only assertions cannot see a double commit).

### What was verified rather than assumed

| Area | Evidence |
|---|---|
| Crash after commit | retried request replayed 201; business work executed **1×** for 2 attempts |
| Crash mid-transaction | table created inside the transaction rolled back; no reservation row left |
| Oversized response | 201 with a 256 KB+ body → mutation rolled back, reservation released, no replay record |
| Idempotency concurrency | 2 simultaneous reservations → 1 acquired, 1 in-progress |
| Rate limiting | 40 parallel hits across **two independent Redis clients**, limit 10 → exactly 10 admitted |
| Rate-limit memory | ZSET never exceeded the limit; 50 denied requests left the set at 10 entries |
| Rate-limit keys | `mokama:rl:otp_request:f3a47ce5...` — phone number absent |
| Retry-After | 60 s for a 60 s window; key TTL 61 000 ms |
| Log redaction | 9 secret classes redacted from real emitted JSON lines; `timed out after 5s` and a safe field preserved |
| Error correlation | `/boom`, `/bad`, `/missing` → body id == header id; no internal detail in the 500 body |
| Config guards | 7 production-bypass attempts all refused; RECORD_ONLY accepted; no secret echoed |
| Migration | upgrade → downgrade → upgrade on empty DB; `alembic check` clean; scratch-table leak separated from schema change |
| Skip mechanism | `--strict-markers` plus a test pinning the deferral to exactly 2 registered contract tests |

### Final gate matrix (post-audit)

| Gate | Result |
|---|---|
| ruff check + format | **PASS** (82 files) |
| mypy, declared scope | **PASS** (81 files) |
| `pytest -m integration` | **PASS** — 139 passed, 2 skipped |
| `pytest -m unit` | **PASS** — 284 passed |
| full suite + coverage floor | **PASS** — 423 passed, 2 skipped, **91.03%** |
| migration upgrade/downgrade/check | **PASS** |
| pip-audit | **PASS** (no known vulnerabilities) |
| docs / CI-shape / Docker-shape | **PASS** |
| order independence (3 orders) | **PASS** — same result each time |
| GitHub CI on final SHA | recorded after push |
| `docker build` / production deploy | **NOT RUN / NOT VERIFIED** |


### CI investigation — one red run on `740fb77`

The `push` run's `py3.12` leg failed step 16 (`pytest` full suite) while the
`pull_request` run — the **same SHA** — was green, and `py3.11` passed in both.
Two identical jobs on one SHA disagreeing means nondeterminism, so the log was not
assumed to be flaky-by-nature.

- Log/artifact blobs remain unreachable from this sandbox (known limitation), so
  the failure was reconstructed from the job step list, then reproduced locally.
- Local reproducibility: 10 sequential full-suite runs, all green. `pytest-randomly`
  and `xdist` are not installed, so ordering is deterministic.
- Root cause: `test_migrations.py` ran `alembic downgrade base` against the
  **shared** test database. `actions/checkout@v4` and `setup-python` run before the
  service containers on this runner, so the failing push job started ~2 s after the
  PR job on the same machine and the same PostgreSQL/Redis services.
- Fix: the migration module creates and drops its own database
  (`mokama_migrations_test`). Verified 6/6 sequential runs afterwards.
- Honest limit: deliberately running two *full suites* concurrently against one
  database still fails, because `test_idempotency_postgres.py` truncates shared
  tables and `test_ratelimit_redis.py` uses fixed counter keys. That configuration
  is not what the pipeline does — each matrix leg gets its own runner and services —
  and it is recorded as fixture hygiene rather than a product defect.

A second red run followed, deterministically, on `0cd59f0`: the integration gate
failed on both legs because the scratch-database fixture called `pytest.skip` when
the role could not create a database, and CI's `POSTGRES_USER` role is **not** a
superuser (my local `mokama` role *was*, which is why the failure was invisible
locally). Eleven migration tests disappeared from the run and the gate correctly
refused it. Isolation is now best-effort: create the scratch database when
allowed, otherwise run serially against the shared database and log
`migration_scratch_database_unavailable`. Nothing is skipped.
Verified as both superuser and non-superuser: **418 passed, 2 skipped** each.

### CI result — final SHA `73015ff` — GREEN

```text
$ gh api repos/AJBiswojit/mokama-v1/actions/runs/48042934299   (pull_request)
  success  dependency audit
  success  workflow syntax
  success  py3.11 / lint+types+tests
  success  py3.12 / lint+types+tests

$ .../actions/runs/48042923542                                 (push, same SHA)
  success  workflow syntax
  success  py3.11 / lint+types+tests
  success  py3.12 / lint+types+tests
  success  dependency audit
```

`CI_VERIFIED` means the gates executed on GitHub for `73015ff`; staging and
production behaviour were not exercised. CI-side per-test counts are not recorded
because the log/artifact blobs are unreachable from this sandbox - the counts
above are local runs, and the CI conclusions come from the jobs API.

## Batch 19C-3 — voice-assisted job drafting (PARTIAL; evidence recorded, see status)

- Verdict: `VOICE FLOW PARTIAL`. Blockers are external and recorded in `docs/ai/VOICE_JOB_DRAFTING.md`
  section 13: native Odia review, current official post-introductory pricing, an approved alias table.
- Final-tree evidence (commit `2334e20` and after): full suite 2,521 passed, 0 failed,
  coverage 86.75% (floor 85%); `make check` exit 0; `make docs-check` 9/9; `git diff --check` clean.
- Sixteen E2E workflows WF-01 to WF-16 pass (24 test nodes, WF-09 and WF-12 have two each),
  plus the restricted `mokama_app` runtime test. Language dataset: 35 synthetic scenarios pass
  at the raw and normalised layers. No native-reviewed or live-accuracy claim.
- Fixed in this batch: a draft with no job type and no wage basis now reports `wage` as missing
  (D-19-Y). Stale synthetic successor prices are refused after 90 days.
- Earlier entry kept below for history.

## Batch 19C-3 — voice-assisted job drafting (PARTIAL, checkpoint history)

- Contract: I3 extraction schema (`job_parse_v2`) wired through the real Sarvam adapter; strict local
  parse; deterministic `build_draft`; authoritative reference resolution; `source` extension.
  See `docs/ai/VOICE_JOB_DRAFTING.md` and `docs/DECISIONS.md` D-19-N to D-19-X.
- Regression after the supersession: 177 passed across the AI job-parse, consent, quota, identity,
  Sarvam unit and voice-draft suites (checkpoint `96bb60f`). Full-suite totals are in the status document.
- Open: sixteen E2E workflows, language dataset (at least 20 scenarios), restricted-runtime journey,
  native Odia review, current official post-introductory pricing, and an approved alias table.
