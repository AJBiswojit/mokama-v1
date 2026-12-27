# Honour Score, event history and appeals (Prompt 08)

## Scope and safety status

Prompt 08 adds the Honour Score engine (Part M M6, refining E8), the owner
history API, the appeal lifecycle with forward compensation, bounded
administrator adjustments, counter maintenance and the unscheduled
`HONOUR_VERIFY` handler. Migration `e4a17c92d5b8` is the sole Alembic head and
adds no tables: it widens `honour_events` with three nullable provenance
columns (`assignment_id`, `reverses_event_id`, `appeal_id`), the composite
foreign keys and uniqueness constraints that bind them, one partial unique
index enforcing one reversal per original event, an extended one-optional-scope
CHECK, and a deferred INSERT trigger validating assignment-party consistency.
Runtime grants remain SELECT/INSERT-only for the application role; the
downgrade guard refuses to drop provenance columns while populated.

Producers own business evidence and event classification; this engine owns
arithmetic. Producers never compute scores. Future workflow producers (jobs,
discovery, requests/booking, payments, per-day work, hourly sessions, disputes,
admin console) do not exist yet; the engine accepts their events through the
typed evidence contract and the synthetic fixtures prove those contracts
without claiming any workflow is live.

## Event matrix and calculation

`app/modules/honour/events.py` is the policy catalogue. Settings are historical
once written: a settings change never rewrites recorded events and never turns
a replay into a new mutation.

| Event | Role | Weight (setting) | Scope | Counter |
| --- | --- | --- | --- | --- |
| `completed_work` | worker | +5 (`HONOUR_COMPLETED_WORK_DELTA`) | assignment | jobs_completed |
| `completed_work` | employer | 0 (counter-only) | assignment | jobs_completed |
| `fast_accept` | worker | +2 (`HONOUR_FAST_ACCEPT_DELTA`, ≤ 5 min, 1 reward/IST day) | assignment | — |
| `no_response` | worker | 0 (frozen) | request | no_responses |
| `rejected_request` | worker | 0 (frozen) | request | — |
| `worker_no_show` | worker | −8 (`HONOUR_NO_SHOW_DELTA`) | work_day/hourly_session | no_shows |
| `worker_cancel` | worker | −6 (`HONOUR_WORKER_CANCEL_DELTA`) | assignment | — |
| `employer_on_time` | employer | +3 (`HONOUR_EMPLOYER_ON_TIME_DELTA`) | assignment | — |
| `funding_missed` | employer | −2 (`HONOUR_FUNDING_MISSED_DELTA`) | funding_obligation | late_fundings |
| `employer_late_cancel` | employer | −3 (`HONOUR_EMPLOYER_LATE_CANCEL_DELTA`, < 12 h) | assignment | — |
| `employer_silent_review` | employer | −1 (`HONOUR_EMPLOYER_SILENT_REVIEW_DELTA`) | work_day/hourly_session | — |
| `dispute_raised` | both | 0 (frozen) | dispute | — |
| `dispute_lost` | both | −5 (`HONOUR_DISPUTE_LOST_DELTA`, explicit fault only) | dispute | — |
| `dispute_won` | both | +2 (`HONOUR_DISPUTE_WON_DELTA`) | dispute | — |
| `dispute_neutral` | both | 0 (frozen) | dispute | — |
| `dispute_frivolous` | both | −3 (`HONOUR_DISPUTE_FRIVOLOUS_DELTA`, explicit finding) | dispute | — |
| `admin_adjust` | both | caller-authorised, |Δ| ≤ min(`HONOUR_ADMIN_ADJUST_MAX`, 10), ≠ 0 | admin_operation | — |
| `correction` | both | −(original effective delta) | honour_event | inverse of original |

Calculation: `score_after = clamp(score_before + requested_delta)` with the
binding 0..100 clamp applied after every delta; `effective_delta =
score_after − score_before`. The event persists requested and effective
deltas, before/after scores, the per-(user, role) sequence, the durable
identity and provenance. Clamped events are recorded with both values (98 + 5
→ requested +5, effective +2). Start score is 50 and labels are the fixed
constants: 85/70/50/30 → Excellent / Good / Average / Below Average / Poor.

Fairness invariants live in the service as well as the registry: the four
zero-weight fairness keys (`HONOUR_NO_RESPONSE_DELTA`,
`HONOUR_REJECTED_REQUEST_DELTA`, `HONOUR_DISPUTE_RAISED_DELTA`,
`HONOUR_DISPUTE_NEUTRAL_DELTA`) are bounded 0..0 and the engine forces zero
regardless of stored configuration. Rejecting requests, not answering them and
raising disputes are never penalised. The employer-side `completed_work`
occurrence is recorded with weight 0 and updates the employer counter only.

Eligibility is re-validated against authoritative rows inside the transaction
under typed, allowlisted evidence: fast acceptance needs
`accepted_at − sent_at ≤ 5 min`, a confirmed booking and the payment mode
contract (escrow funding proof only where the assignment is ESCROW; a RECORD_ONLY
own contract never fails for lacking escrow). A funding failure is never a
worker rejection or no-show. No-show requires the cutoff
`min(start + 4 h, end)` reached, and is rejected under any no-fault exception
or recorded arrival. Late cancellation needs `cancelled_at > shift_start −
12 h`: exactly 12 hours is not penalised. E9 compensation still applies at
exactly 12 hours; that separate monetary boundary does not create an Honour event.
Dispute penalties need explicit fault attribution; losing is never frivolous and
payout splits never imply fault.

## Durable identity and dedupe

Event identity is `event_type:scope_type:scope_id:user_id:role` (≤ 255
characters, Part D7), stored in `honour_events.idempotency_key` with a UNIQUE
constraint. Scope ids name the authoritative business occurrence (assignment,
request, work day, hourly session, dispute, funding obligation, original Honour
event, or `admin_id.operation_ref`). Replay of the same identity returns the
original persisted outcome (`duplicate: true`); a conflicting reason or
authorised delta under the same identity is rejected. This identity outlives
HTTP idempotency keys; administrative adjustments additionally use the caller-
scoped operation reference so the operation survives idempotency expiry.
Admin identity: `admin_adjust:admin_operation:{admin_id}.{operation_ref}:
{user_id}:{role}`; corrections: `correction:honour_event:{original_id}:
{user_id}:{role}`.

## Transaction ownership and lock order

`HonourScoreService.apply_event` never opens an independent transaction: it
joins the caller's Unit of Work and commits atomically with the producing
business operation (score, counters, event row, audit row and notification
outbox intent). Lock order is documented and enforced in code: the profile row
(`SELECT ... FOR UPDATE`) is locked first, eligibility is rechecked after the
lock (the fast-accept daily cap is decided under the lock, so two concurrent
producers cannot both receive the reward), then the per-(user, role) sequence
is allocated and the append-only event is written. Nested Units of Work are
rejected by the existing `TransactionOwnershipError` guard.

## Counters

Counters carry binding business meanings only: worker `jobs_completed`,
`no_shows`, `no_responses`; employer `jobs_completed`, `late_fundings`.
Zero-delta events update counters where the business occurrence requires it
(employer completion, no-response diagnostics). Counters never go negative.
Admin adjustments never touch counters. An approved appeal corrects the
derived counter of the overturned finding (the correction event carries the
inverse counter effect, floored at zero) without erasing events. Score and
counter changes share one transaction and roll back together.

## History (GET /api/v1/me/honour)

Owner-only: the authenticated principal sees exactly their own Honour state,
optionally filtered by role context. Items expose only allowlisted fields:
event id/type, translatable reason code, bounded reason text, role, requested
and effective deltas, before/after scores, per-role sequence, safe business
references (job/assignment/dispute/reversal ids), timestamp and appeal state.
No ORM objects, private dispute evidence or admin notes cross the boundary.
Pagination is a deterministic keyset over `(created_at DESC, id DESC)` with
combined-role pages that never skip or duplicate; cursor tokens are signed and
bound to the caller, the `honour_history` purpose and the role filter.

## Appeals (POST /api/v1/me/honour/events/{id}/appeals)

Appeals target the caller's own eligible original events. Corrections and the
pure diagnostic events (`no_response`, `rejected_request`, `dispute_raised`)
are not appealable; zero-delta events with consequential findings are.
Submission never changes the score and never emits a score notification. One
review lifecycle per original event: no deadline (the 72-hour SLA is a review
target, `HONOUR_APPEAL_SLA_SECONDS`), no auto-approval, no withdrawal, no
automatic reopen. Evidence is a bounded typed statement only.

Decision (moderator + super_admin; support denied) requires the current
session, an attested reviewer identity and authoritative identity association:
a linked admin can never decide their own marketplace record, and if
independence cannot be established the decision is blocked. Rejecting preserves
the score and records the reason, audit row and one decision notification.
Approving commits, atomically, the final appeal state, the compensation event,
the score change, the counter correction, the audit row and the notification.
Approved appeals always have a correction. Reversal is forward compensation
only: −(original effective delta), clamped; one reversal per original event
(`uq_honour_events_reverses_once`), no reversal of a reversal. Zero-effective
corrections are still recorded (and notify); a clamped reversal undoes only the
effective delta (the +5 that clamped to +2 reverses as −2). Historical
requested deltas stay visible for audit.

## Administrator adjustment (POST /api/v1/admin/honour/adjust)

moderator + super_admin (support permanently denied), current session plus
recent password+TOTP proof (the five-minute Prompt 06 contract;
`recent_totp_required` otherwise). Explicit target user and role; nonzero
|Δ| ≤ min(`HONOUR_ADMIN_ADJUST_MAX`, 10); mandatory bounded reason; durable
caller-scoped operation id plus the HTTP idempotency key; conflict-of-interest
block; in-transaction authority recheck; append-only audit; notification.
There is no set-score endpoint and adjustments never touch counters.

## Notifications

Reuse of the Prompt 07 pipeline: `honour.score_changed` → `honour_changed` is
emitted when the effective delta is nonzero (never for zero-weight request
events and never for corrections); the new `honour_appeal_decided` code (en/hi/or,
template v1) covers both outcomes in one message that also references any
resulting correction, so no redundant overlapping messages are sent. Corrections
notify at any impact level through that decision message. Outbox intents are
written in the owning transaction keyed `honour.score_changed:{event_key}` /
`honour.appeal_decided:{appeal_id}`; provider calls never run inside it.
Audience isolation, template versioning, immutable rendered snapshots and the
existing durable dedupe apply unchanged.

## HONOUR_VERIFY

`app/modules/honour/verify.py` implements the 08-owned, UNSCHEDULED handler
(Prompt 09 will schedule it; `HONOUR_APPEAL_OVERDUE` belongs to a later
prompt). In one consistent REPEATABLE READ snapshot it validates per chain:
sequence contiguity, score continuity, the requested/effective relationship,
clamping, profile↔final-event agreement and label correctness, and reversal
identity plus uniqueness. Eventless profiles are counted as an honest boundary
state; the handler never fabricates genesis events and never repairs anything.
Discrepancies are structured diagnostics appended as `honour.verify_mismatch`
audit rows keyed by a content hash, so repeated alerts for an unchanged
discrepancy are deduplicated.

## Producer responsibilities and limitations

Producers must supply the typed evidence, the authoritative occurrence id as
scope and the classification; they must call the engine inside their own
transaction and must not duplicate the arithmetic. Limitations: no live
workflow producer exists yet (Prompt 02+); the employer `completed_work`
policy is RESOLVED per D-08-03 (worker +5 with the worker counter, employer
requested delta 0 with the employer counter only, the separate +3
`employer_on_time` reward keeping its own eligibility — never an employer +5);
forward compensation cannot rewrite history (clamped reversals
restore only the effective delta and the original requested value stays
visible); counters are derived summaries, not the event log; appeal review
quality (SLA, evidence beyond the bounded statement) is out of scope for V1.

## Settings added (owner 08)

`HONOUR_{COMPLETED_WORK,FAST_ACCEPT,NO_RESPONSE,REJECTED_REQUEST,NO_SHOW,
WORKER_CANCEL,EMPLOYER_ON_TIME,FUNDING_MISSED,EMPLOYER_LATE_CANCEL,
EMPLOYER_SILENT_REVIEW,DISPUTE_RAISED,DISPUTE_LOST,DISPUTE_WON,
DISPUTE_NEUTRAL,DISPUTE_FRIVOLOUS}_DELTA`, `HONOUR_FAST_ACCEPT_DAILY_LIMIT`
(default 1), `HONOUR_ADMIN_ADJUST_MAX` (default 10, bounded 1..10). No key is
HTTP-editable. Historical weights are immutable.

## Verification evidence

`make ci-tests` (integration must execute → unit → full with coverage floor)
passes with 818 tests (453 unit / 365 integration, zero skips) at 87.75%
coverage against the 85% floor on real PostgreSQL 16 and Redis 6.2 with
independent sessions and clients; the Honour module itself reports 86%
separately (events 97%, repository 92%, router 94%, service 80%, verify 92%).
Strict mypy over `app`, `scripts`, `tests` and ruff checks pass; `docs-check`,
`docker-validate`, CI-workflow validation, lockfile check and the dependency
audit pass. Migration tests cover prior-state upgrade, fresh install, guarded
downgrade, restricted runtime grants and zero autogenerate drift against the
single head `e4a17c92d5b8`. The Prompt 08 merge-gate suite
(tests/integration/test_honour_merge_gate.py) adds focused evidence for the
D-08-03 resolution matrix, outer/mandatory-outbox/audit rollback, durable
admin operation identity across HTTP idempotency expiry, forward compensation
and zero-effective corrections, single-final-decision contention, restricted
`mokama_app` execution with append-only denial, DB-boundary reversal
constraints, Prompt 07 outbox materialization, the HONOUR_VERIFY detection
battery with alert dedupe and REPEATABLE READ snapshots, and confidentiality
spot-checks; tests/integration/test_admin_security.py proves a backup-code
session can never satisfy recent-TOTP proof.
