# Scheduler (Prompt 09) — design, contracts, and evidence

> **Status:** Prompt 09 is **MERGED** (PR #11, merged to main at
> `557224328d500cd138c3ca2f3c87ca7f74c61de8`, reviewed head `318022e`). It
> implements the durable scheduler infrastructure per **Part M8** (binding) and
> **Part E11** (algorithm), plus the owner's binding approval corrections. This
> document describes the shipped code. Prompt 08 (Honour chain verification) is
> **MERGED** and its `run_verification` is the `HONOUR_VERIFY` handler. Prompt 10
> consumes the scheduler unchanged and adds the `JOB_EXPIRE` handler
> (`docs/JOBS.md`).

## 1. What shipped

| Area | Location |
| --- | --- |
| Durable action schema | `scheduled_actions` (Prompt 02 table, extended), migration `a7c3f5e82b41` |
| Lifecycle service | `app/modules/scheduler/service.py` |
| SQL only | `app/modules/scheduler/repository.py` |
| Execution contracts | `app/modules/scheduler/contracts.py` |
| Timer manifest (60 entries) | `app/modules/scheduler/manifest.py` |
| IST recurrence materializer | `app/modules/scheduler/recurrence.py` |
| Production handlers (6) | `app/modules/scheduler/handlers.py` |
| Engine | `app/workers/scheduler_loop.py` (`SchedulerEngine.tick`) |
| Wiring | `app/workers/arq_app.py` (cron every 15 s), `app/api/health.py` |
| Producers | `app/modules/users/service.py` (SLA timers at submission), `app/modules/admin_console/reviews.py` (cancel at decision) |

## 2. Durable logical action identity (binding correction 1)

Every action carries a **unique `logical_key` that is unique across ALL
lifecycle states** — `done`, `cancelled`, `failed` and `superseded` included —
not just `pending`/`running`:

```
business:   {ACTION_TYPE}:{entity_type}:{entity_id}:v{generation}
occurrence: {ACTION_TYPE}:daily:{IST local date}:v{generation}
```

Examples: `APPROVAL_QUEUE_SLA_20H:approval_request:{uuid}:v1`,
`HONOUR_VERIFY:daily:2026-12-10:v1`, `REQUEST_EXPIRE:job_request:{uuid}:v1`.

Consequences, all enforced in `service.py` and tested:

* **Replay never recreates or resets.** `schedule()` on an existing key returns
  the existing row untouched (status, `run_at`, attempts preserved) — including
  after `done`, `cancelled`, `failed`, `superseded`.
* **Conflicting payloads are rejected** (`ActionConflictError`); identical
  payloads are idempotent. The unique index is the race arbiter (insert savepoint
  → `None` on conflict).
* **Supersession = authorized new generation**: `generation + 1`, new logical
  key, old row links `superseded_by` (FK `RESTRICT`, self-reference CHECK).
  The old row leaves the active set **before** the new row is inserted (the
  partial unique index `uq_scheduled_actions_active_entity` on
  `(action_type, entity_id) WHERE status IN ('pending','running')` enforces one
  active generation; supersession is atomic — both or neither).
* `entity_id` alone (e.g. UUID5 occurrence ids) is never the deduplication
  authority — the logical key is.

## 3. Lock order (binding correction 2)

One coherent order for every transaction (tests assert the scheduled-action row
is fenced **after** the business row lock):

```
business rows (M8 order: job → assignment → request → work unit →
               capture/tranche → operation → dispute)
  → scheduled_actions row (FOR UPDATE, fence validation)
```

`HandlerContext.fence()` locks the action row and verifies: `status='running'`,
`lease_token`, `fencing_token`, unexpired `lease_expires_at`, not
`cancelled_at`, not `superseded_by`. Any mismatch raises `StaleClaimError` —
the fence is mandatory before the transition; the engine refuses completions
from unfenced Mode A handlers. Fencing protects **business mutations**, not
just completion bookkeeping: a stale worker's handler may attempt its business
write first, but the fence rejects the stale claim and the transaction rolls
back the write (evidence: `test_stale_worker_cannot_commit_business_mutation`,
7-step scenario with a synthetic DB-only handler whose committed business
effect is an observable audit row — exactly one effect ever commits).

Lock discipline facts (no impossibility claims):

* Due-batch claims use `FOR UPDATE SKIP LOCKED`, so a concurrent claim or lease
  recovery **skips** — never steals — an action row held by an open Mode A
  mutation transaction (evidence:
  `test_mode_a_mutation_transaction_blocks_reclaim_until_commit`).
* Cancellations and executions coordinate through the same action-row lock:
  a cancel either wins before claim, wins against a running handler (whose
  fence then rejects the obsolete transition), or observes the completed state
  and returns `refused_completed` — it can never report a committed effect
  undone (evidence: `test_cancel_and_execution_concurrency_outcomes`).
* Lock **inversion remains possible** between producer, cancel, supersession
  and executor paths. Deadlocks are **not** claimed impossible: PostgreSQL
  detects them (and lock waits are bounded by a 5 s `statement_timeout`), and
  the contract is that only fully rolled-back operations are retried, bounded
  by the per-attempt budget (`test_outer_transaction_rollback_removes_action_intent`
  covers the all-or-nothing side). Supersession additionally orders its own
  work deterministically (cancel old + flush, then insert generation+1) to
  avoid racing the `(action_type, entity_id)` active-state uniqueness.

## 4. Dispatcher (E11 algorithm)

`SchedulerEngine.tick()`, every 15 s (ARQ cron `second={0,15,30,45}`):

1. **Recover** expired leases (`lease_expires_at <= now`, `SKIP LOCKED`):
   `attempts < 6` → `pending` with backoff; `attempts >= 6` → `failed`
   (`error_class='exhausted'`) + audit + admin alert.
2. **Materialize** the latest due recurring occurrence per type (§6) and
   reconcile pre-Prompt 09 approval submissions (bounded, idempotent).
3. **Claim** ≤ 50 due rows (`status='pending' AND run_at<=now ORDER BY run_at
   LIMIT 50 FOR UPDATE SKIP LOCKED`), lease `now+120 s`, `fencing_token += 1`,
   `attempts += 1` — **attempts are reserved at claim time**, so a crash after
   the claim commit burns one attempt. Claims commit **before** execution.
4. **Execute** sequentially, honoring `request_stop()` between actions.
5. **Heartbeat** `mokama:scheduler:heartbeat` = `{tick_at, instance,
   lag_seconds, claimed, status}` (SET-only after a successful tick; TTL 120 s;
   multi-instance safe — last writer wins and every instance writes only
   operation facts). `lag_seconds = now − oldest due run_at` (no new metrics
   framework).

## 5. Retry & failure classes (no jitter — binding correction 4)

* First five retries: **exactly** 30 s / 120 s / 600 s / 3600 s / 3600 s after
  failures 1–5 (never randomized). The 6th durable claim is terminal:
  `failed`, `error_class='exhausted'`, `completed_at`, mandatory
  `scheduler.action_failed` audit (`entity_type='scheduled_action'`,
  `catalogue_type='scheduler_action_failed'`) + admin alert + structured log.
* `run_at` moves for retries but `original_run_at` (due provenance) is never
  rewritten.
* Failure classes (`contracts.FailureClass`): `retryable_infra`,
  `invalid_payload` (terminal), `unsupported_handler` (terminal),
  `obsolete` (safe-noop path), `definitive_rejection` (terminal),
  `uncertain_external` (terminal — never auto-retried), `exhausted`.
  `failure_class_for()` classifies exceptions; invalid payloads and
  unsupported handlers fail after **one** durable claim.

## 6. Recurrence

IST daily occurrences at the spec time (`02:00` OTP_LOG_PURGE/RETENTION_JOBS,
`03:00` HONOUR_VERIFY/LEDGER_VERIFY, `17:30` DISPUTE_OVERDUE_DIGEST,
`03:00` RECONCILE — see manifest). Occurrence identity covers every lifecycle
state (§2). **Catch-up = the most recent due occurrence only** — a multi-day
gap materializes exactly one occurrence (never future or backlog floods).
Period-based recurring types (PROVIDER_RECONCILE, INTEREST_PAYOUT,
INTEREST_RECONCILE) carry business identities until their owning prompt defines
period materializers.

Boundary semantics (evidence: `test_recurrence_second_level_ist_boundaries`,
`test_recurrence_covers_local_dates_and_catches_up_latest_only`):

* At `01:59:59` IST the latest due occurrence is the **prior day's**; the
  occurrence flips at exactly `02:00:00` (`03:00:00` likewise) and remains the
  latest at `02:01` — run times are pinned to the IST instant and never drift
  with the UTC date change (a UTC midnight rollover creates no occurrence).
* Concurrent materializers produce exactly one occurrence: the unique
  `logical_key` decides the race (evidence:
  `test_concurrent_recurrence_materializers_create_one_occurrence`, plus the
  existing unique-violation path in the recurrence suite).
* The tick is a **registered ARQ recurring entrypoint**
  (`cron:run_scheduler_tick`, `:00/:15/:30/:45`, `run_at_startup`) while the
  Prompt 07 notification outbox polling keeps its own five-second cron entry —
  nothing was removed from the worker (evidence:
  `test_scheduler_tick_entrypoint_is_registered_with_arq`,
  `test_arq_app_registry_contract`).

## 7. Execution modes

* **Mode A — single owning transaction** (`HandlerContext`): fence + business
  locks + live revalidation + transition + audit + outbox + completion in one
  transaction; any failure rolls back the business effect (the attempt remains
  consumed). If **persisting the completion** itself fails, the entire
  mutation transaction — business effect and audit included — rolls back and
  the claim survives as a retry (evidence:
  `test_completion_persistence_failure_rolls_back_business_effect_and_audit`).
  Used by: `APPROVAL_QUEUE_SLA_20H/_24H`, `OTP_LOG_PURGE`, `RETENTION_JOBS`.
* **Mode B — self-managed, replay-safe only** (`SelfManagedContext`):
  `HONOUR_VERIFY` and `LEDGER_VERIFY`. **Honest description of progress:**
  the replay-stable state map (`scheduled_actions.result.state.done_operations`)
  exists **in process memory while the handler runs** and is persisted only at
  graceful boundaries — completion and every retryable failure (via
  `record_failure`). A **hard process crash loses the map entirely**
  (evidence: `test_mode_b_hard_crash_loses_in_memory_progress_but_durable_dedupe_protects`);
  the retry then re-invokes the handler for **all** operations. Consequences,
  stated without exaggeration:

  * handler invocation is **at-least-once**, not exactly-once — no universal
    exactly-once handler-execution or business-effect claim is made for
    arbitrary handlers;
  * the **durable** authority against duplicated logical alerts is the
    content-keyed audit row (`verify:<sha256 kind|subject|detail>`) — the same
    replay proof the HONOUR_VERIFY suite establishes — plus the owning module's
    idempotent effects (e.g. Prompt 08's own idempotency keys);
  * repeated handler execution after a crash is **not** the same as repeated
    logical alerts: execution may repeat, alerting does not.

## 8. Handlers (production registry: exactly these eleven)

| Action | Mode | Work |
| --- | --- | --- |
| `HONOUR_VERIFY` | B | delegates to Prompt 08 `run_verification`; never repairs |
| `LEDGER_VERIFY` | B | F7 items 4–6 **read-only**: unbalanced ledger groups, tranche `amount = released+refunded+held` breaks, stuck `RELEASING`/`REFUNDING` > 30 min + `PENDING_FUNDING` past `funding_deadline`, holds expiring within 24 h → `ledger.verify_mismatch` audit (`entity_type='ledger_verification'`) deduplicated by sha256 content key. **No provider reconciliation** (Prompt 14) and no fake reconciliation handler |
| `APPROVAL_QUEUE_SLA_20H` | A | 20 h reminder: locks the `approval_requests` row first, fence, live revalidation (still `submitted` **and** payload `submitted_at` matches, else `noop`), audit `scheduler.approval_sla_reminder` (`catalogue_type='approval_overdue'`). **Never auto-approves/rejects** |
| `APPROVAL_QUEUE_SLA_24H` | A | same at due time: audit `scheduler.approval_sla_overdue` |
| `OTP_LOG_PURGE` | A | J4: hashed-only `otp_events` older than 30 days, 500×100 batches |
| `RETENTION_JOBS` | A | 12-month notification retention: deletes evidence-free notifications + their deliveries (provider_message_id/outcome NULL, status ∈ sent/delivered/failed), preserves `MANDATORY_SECURITY_TYPES` + recovery notice types and any row with provider evidence; reports purged/preserved counts |

Actions in the manifest **without** a handler cannot be scheduled
(`UnsupportedActionError`) and any stray row of an unimplemented type fails
observably (`unsupported_handler`) without crashing the loop. No synthetic
handlers exist in the production registry.

## 9. Producer integration

* `users/service.submit()`: the two SLA timers commit **in the same
  transaction** as the `ApprovalRequest` (durable identity
  `APPROVAL_QUEUE_SLA_{20H,24H}:approval_request:{id}:v1`, `run_at` = submission
  + 20 h/+ 24 h, payload carries `submitted_at` for revalidation).
* `admin_console/reviews.decide()` (`kind='approvals'`): cancels both timers in
  the decision transaction (E11 step 6). A timer that already fired reports
  `refused_completed` and is never retroactively cancelled. Legacy submissions
  without timers are tolerated.
* `service.reconcile_approval_sla()` (bounded, idempotent, run each tick):
  schedules missing timers for pre-Prompt 09 `submitted` requests. Completed/
  cancelled occurrences are never recreated and no historical alert is
  fabricated — an overdue legacy submission gets one genuine current alert.

## 10. Heartbeat & readiness

* Heartbeat: `mokama:scheduler:heartbeat` (§4), written only after a real tick —
  a bare heartbeat task cannot mask a dead scheduler. **Failure matrix**: a
  tick that raises before its final step writes **no** heartbeat (the key goes
  stale and `/readyz` fails at 60 s — evidence:
  `test_failed_tick_does_not_extend_heartbeat`); a Redis outage degrades
  readiness signalling only — claims, executions and commits continue and the
  heartbeat write is logged as a warning, never fatal (evidence:
  `test_redis_unavailable_still_executes_committed_work`); multi-instance
  safety is last-writer-wins with per-instance payload (`instance`, `tick_at`)
  and each instance writes only its own operational facts; a 15 s tick lag is
  tolerated by the 60 s gate (one missed tick plus clock skew).
* `/readyz` treats the heartbeat as a **required** check: readiness fails when
  the key is missing, unparsable, or `tick_at` older than 60 s
  (`scheduler_heartbeat_max_age_seconds`). `/healthz` liveness stays green
  during a scheduler outage. `worker` and `outbox_publisher` remain
  `background` components (`not_implemented`, excluded from the readiness
  decision) because no heartbeat contract exists for them.

## 11. Schema (one forward migration after `e4a17c92d5b8`)

`a7c3f5e82b41` extends the existing Prompt 02 `scheduled_actions` table
(66-table inventory unchanged) and adds the `otp_events` `created_at` index: `logical_key` UNIQUE (legacy rows backfilled
`'legacy:'||id` — no fabricated history), `generation`, `original_run_at`,
`result` JSONB, `cancelled_at`/`cancel_reason`, `superseded_by` (FK RESTRICT +
self-reference CHECK + coherent-state CHECKs), `error_class`. No history is
rewritten; downgrade drops only Prompt 09 objects. `alembic check` is clean.

## 12. Outbox privilege defect (§24) — before/after

Reproduced on scratch DB `mokama_outbox_repro` with the real `mokama_app` role:
`UPDATE outbox_events` failed with `InsufficientPrivilegeError` (table-level
`INSERT,SELECT` only). The migration then grants **column-level** `UPDATE` on
exactly `status, published_at, attempts, next_attempt_at, lease_token,
lease_expires_at, fencing_token, claimed_at, last_attempt_at, last_error` —
verified after: those 10 columns update; `payload`/`event_key` UPDATE, DELETE
and TRUNCATE remain denied. No `DELETE`/`TRUNCATE` grants were ever issued,
workers never run as the migration owner, and no table-level UPDATE grant
exists.

Evidence (restricted runtime, authenticated `mokama_app` engine — no `SET
ROLE`, no direct-owner UPDATE shortcuts): `test_outbox_privilege_matrix_is_exactly_ten_lifecycle_columns`
(asserts the granted column set is exactly the ten, per-column UPDATE works,
identity/payload columns and DELETE/TRUNCATE stay denied) and
`test_outbox_publisher_full_lifecycle_via_restricted_runtime` (the Prompt 07
publisher's full lifecycle riding those columns as `mokama_app`: durable event
creation, fenced claim + lease (`lease_token`, `fencing_token`, `claimed_at`,
`lease_expires_at`), notification materialization + ack (`status`,
`published_at`), transient failure with retry scheduling (`attempts`,
`next_attempt_at`, `last_error`, `last_attempt_at`), successful reprocessing,
and a definitive template failure).

### The ten columns and the checklist names

The merge-gate checklist names the ten as `claimed`, `claimed_at`,
`lease_expires_at`, `attempts`, `last_error`, `status`, `processed_at`,
`next_retry_at`, `recovery_sent_at`, `updated_at`. The shipped schema (Prompt
07's `outbox_events`, migration `a7c3f5e82b41`) uses the names shown above;
five checklist names are paraphrases of what actually exists, and the mapping
is documented rather than invented columns being added:

| Checklist name | Schema column(s) | Lifecycle state it controls |
| --- | --- | --- |
| `claimed` | `claimed_at` + `lease_token` + `fencing_token` | claim ownership: which worker run holds the event and under which fence generation |
| `claimed_at` | `claimed_at` | when the current claim was taken (lease clock anchor) |
| `lease_expires_at` | `lease_expires_at` | when the claim lapses and the event becomes reclaimable |
| `attempts` | `attempts` | attempt budget consumption (exhaustion → `failed`) |
| `last_error` | `last_error` | last failure's error code for observability/backoff |
| `status` | `status` | lifecycle state: `pending` → `processed`/`failed` |
| `processed_at` | `published_at` | acknowledgement timestamp of successful materialization |
| `next_retry_at` | `next_attempt_at` | when a transient failure becomes claimable again |
| `recovery_sent_at` | `last_attempt_at` (+ `last_error`) | last processing attempt (failure/recovery evidence); no separate recovery-sent marker exists |
| `updated_at` | *(no such column)* | `outbox_events` has immutable `created_at` only; lifecycle timing lives in the columns above |

Every row above maps to a column the restricted publisher demonstrably updates
through `mokama_app` (see the two tests named above).

## 13. Known limitations (genuine, not hidden)

1. **Admin alert delivery**: terminal scheduler failures and SLA alerts are
   recorded as mandatory audit events (`scheduler.action_failed`,
   `scheduler.approval_sla_*` with `catalogue_type`) plus structured logs and
   the localized `scheduler_action_failed`/`approval_overdue` templates. The
   codebase has **no admin-recipient notification delivery channel** today
   (notifications FK to `users`; the admin alert catalogue types
   `approval_overdue`/`stuck_payment`/… are reserved without producers); the
   delivery surface is expected with Prompt 13's admin dashboard. No user
   delivery path was invented for admin-only alerts.
2. The manifest is a **superset**: it governs all §28 canonical action-type
   names (mandatory) alongside the Part M8 narrative timer-table names. The
   equivalence policy is now codified in code (`ALIAS_TO_CANONICAL` in
   `manifest.py`): an alias is never separately executable — the canonical
   name is the single authoritative future action identity, the alias stays
   manifest-only, and `production_registry()` refuses to register an alias
   (tests: `test_alias_policy_aliases_are_never_separately_executable`,
   manifest consistency checks). The full per-name inventory, including the
   honest 37-vs-33 count note, is §14.
3. Period-based recurring types (provider reconcile, interest) are declared
   but not materialized until their owners define period semantics.
4. `test_ledger_verify_real_persisted_fixture_evidence` runs the F7 checks
   over **real persisted fixtures** (full identity→job→assignment→work→tranche
   chain plus real `ledger_groups`/`ledger_entries`): a valid balanced state
   produces no false discrepancy; each finding class fires against its own
   fixture; ledger/tranche rows are byte-identical before and after (the
   checks never repair); repeats dedupe on the durable content key. Provider
   reconciliation remains Prompt 14's scope.
5. Odia/Hindi template translations are English strings (existing pattern);
   translation can be a follow-up localization task.
6. **Retention interval**: "12 months" is implemented as a **fixed 365-day
   interval** (`NOTIFICATION_RETENTION_DAYS = 365`, strict `created_at <
   now - 365 days`), not calendar months. The exact boundary row survives.
   Preserved: recent rows, deliveries with any recorded `outcome`, deliveries
   with `provider_message_id` receipt evidence, deliveries not in a clean final
   state, and `MANDATORY_SECURITY_TYPES`/recovery notice types (evidence:
   `test_retention_preserves_uncertain_evidence_and_recent_rows`). The OTP
   purge is a strict 30-day cutoff on `otp_events` **only** — challenge,
   rate-limit, lockout and session security state is untouched (evidence:
   `test_otp_purge_boundary_and_security_state_preserved`).
7. **Heartbeat semantics**: a failed tick writes **no** heartbeat (readiness
   cannot be kept warm by crashing work — evidence:
   `test_failed_tick_does_not_extend_heartbeat`); a Redis outage degrades
   readiness signalling only — scheduled work still claims, executes and
   commits (evidence: `test_redis_unavailable_still_executes_committed_work`).
   The 60 s staleness gate tolerates one missed 15 s tick plus clock skew.

## 14. Timer-manifest traceability inventory (merge gate)

### Count note (honest)

The recovery of §28 produced **33** canonical action-type names, while the §28
inventory header says **37** timer rows. Four names from the source rows were
not recoverable with confidence. They are **not invented here** — no synthetic
name fills the gap. The manifest therefore holds all 33 recoverable canonical
names plus the Part M8 narrative timer names (60 entries total); the missing 4
must be re-supplied by the specification owner before their workflows are
activated.

### Per-name inventory

`relation` values: **same** = the §28 canonical name and the M8 narrative name
are one operation; **alias (codified)** = established equivalence, one
authoritative identity enforced in code; **UNRESOLVED** = the recovered
evidence cannot decide whether the two names are one operation or two — the
owning prompt must confirm before either is activated; **distinct** = unique
operation. Every action identity follows `TYPE:entity:{id}:vN`, and per
equivalence exactly one name is authoritative.

| §28 canonical name | Declared owner | M8 narrative name(s) | Relation | Authoritative future identity | Status |
| --- | --- | --- | --- | --- | --- |
| `HONOUR_VERIFY` | 08 | same | same | `HONOUR_VERIFY:recurring_occurrence:{id}:v1` | **executed** (Prompt 09 registry) |
| `OTP_LOG_PURGE` | 09 | same | same | `OTP_LOG_PURGE:daily:{date}:v1` | **executed** |
| `RETENTION_JOBS` | 09 | same | same | `RETENTION_JOBS:daily:{date}:v1` | **executed** |
| `LEDGER_VERIFY` | 09 | same | same | `LEDGER_VERIFY:daily:{date}:v1` | **executed** |
| `APPROVAL_QUEUE_SLA_20H` | 05/06 | same | same | `APPROVAL_QUEUE_SLA_20H:approval_request:{id}:v1` | **executed** |
| `APPROVAL_QUEUE_SLA_24H` | 05/06 | same | same | `APPROVAL_QUEUE_SLA_24H:approval_request:{id}:v1` | **executed** |
| `SESSION_REMINDER` | 12 | `HOURLY_CLOCK_OUT_REMINDER` | **alias (codified)** | `SESSION_REMINDER:hourly_session:{id}:v1` | **implemented** (Prompt 16, O5') |
| `RECONCILE` | 14 | same | same | `RECONCILE:daily:{date}:v1` | manifest-only |
| `PROVIDER_RECONCILE` | 14 | same | same | `PROVIDER_RECONCILE:provider_settlement:{id}:v1` | manifest-only |
| `MATCH_AUTOEXPIRE` | 11 | same | same | `MATCH_AUTOEXPIRE:job_match:{id}:v1` | manifest-only |
| `INTEREST_PAYOUT` | 11 | same | same | `INTEREST_PAYOUT:interest_accrual_run:{id}:v1` | manifest-only |
| `DAILY_SUMMARY` | 12 | — (none) | distinct | `DAILY_SUMMARY:user_daily_summary:{id}:v1` | manifest-only |
| `PAYMENT_ESCALATION` | 13 | `EXTERNAL_PAYMENT_ESCALATE` is a different entity (`external_payment_record`) | UNRESOLVED | `PAYMENT_ESCALATION:payment:{id}:v1` | manifest-only |
| `DISPUTE_DUE_REMINDER` | 17 | `DISPUTE_RESPONSE_DUE` (17) | retired alias of `DISPUTE_RESPONSE_DUE` (never executed) | `DISPUTE_DUE_REMINDER:dispute:{id}:v1` | alias-retired (Prompt 17) |
| `DISPUTE_SLA_24H` | 13 | `DISPUTE_SLA_24H` (17) | same | `DISPUTE_SLA_24H:dispute:{id}:v1` | implemented (Prompt 17) |
| `DISPUTE_SLA_48H` | 13 | `DISPUTE_SLA_48H` (17) | same | `DISPUTE_SLA_48H:dispute:{id}:v1` | implemented (Prompt 17) |
| `DISPUTE_OVERDUE_DIGEST` | 13 | same (17) | same | `DISPUTE_OVERDUE_DIGEST:daily:{date}:v1` | implemented (Prompt 17) |
| `JOB_EXPIRE` | 10 | same | same | `JOB_EXPIRE:job:{id}:v1` | manifest-only |
| `REVIEW_EXPIRE` | 05/06 | same | same | `REVIEW_EXPIRE:document_review:{id}:v1` | manifest-only |
| `REQUEST_EXPIRE` | 12 | same name; M8 entity is `job_request` | resolved: the job-request offer | `REQUEST_EXPIRE:job_request:{id}:v1` | **implemented** (Prompt 12) |
| `BOOKING_EXPIRE` | 14 | **not** `FUNDING_WINDOW_EXPIRE` (different subject) | UNRESOLVED — ownership corrected to 14; see D-12-10 | `BOOKING_EXPIRE:booking:{id}:v1` | manifest-only, unregistered |
| `FUNDING_DEADLINE` | 11 | same (`escrow_tranche`); distinct from `TRANCHE_FUNDING_EXPIRE` (`funding_order`) and `FUNDING_WINDOW_EXPIRE` (`funding_obligation`) | same (distinct entities ⇒ distinct operations) | `FUNDING_DEADLINE:escrow_tranche:{id}:v1` | manifest-only |
| `SCHEDULE_RELEASE` | 13 | same | same | `SCHEDULE_RELEASE:payment_schedule:{id}:v1` | manifest-only |
| `JOB_STATUS_REMINDER` | 13 | same | same | `JOB_STATUS_REMINDER:job:{id}:v1` | manifest-only |
| `WORKER_RESPONSE_SLA` | 13 | same | same | `WORKER_RESPONSE_SLA:job_offer:{id}:v1` | manifest-only |
| `CLAIM_REVIEW_SLA` | 13 | same | same | `CLAIM_REVIEW_SLA:payment_claim:{id}:v1` | manifest-only |
| `RECONCILIATION_MISMATCH` | 13 | same | same (distinct from `STUCK_PAYMENT`) | `RECONCILIATION_MISMATCH:payment:{id}:v1` | manifest-only |
| `STUCK_PAYMENT` | 13 | same | same | `STUCK_PAYMENT:payment:{id}:v1` | manifest-only |
| `INTEREST_RECONCILE` | 13 | same | same | `INTEREST_RECONCILE:interest_period:{id}:v1` | manifest-only |
| `LEDGER_CLOSE` | 13 | same | same | `LEDGER_CLOSE:accounting_period:{id}:v1` | manifest-only |
| `REFUND_SLA` | 13 | same | same | `REFUND_SLA:refund:{id}:v1` | manifest-only |
| `WORKER_REVIEW_SLA` | 13 | same | same | `WORKER_REVIEW_SLA:worker_review:{id}:v1` | manifest-only |
| `EMPLOYER_REVIEW_SLA` | 13 | same | same | `EMPLOYER_REVIEW_SLA:employer_review:{id}:v1` | manifest-only |

The manifest additionally declares the Part M8 narrative timer names not in the
recoverable §28 set (e.g. `AUTO_APPROVE`, `NO_SHOW_*`, `WORK_FINISH_REMINDER`,
`NEXT_DAY_FUNDING_*`, `HOLD_EXPIRY_WARNING`, `TRANCHE_STUCK_CHECK`,
`HONOUR_APPEAL_OVERDUE`, …). They are manifest-only declarations for their
owning prompts (10–18) and are covered by the same rules: one identity
pattern, never schedulable without a registered handler, never invented
workflows.

### Verification facts (asserted in tests)

* Exactly **eleven** handlers exist in `production_registry()`, matching the
  eleven implemented manifest entries
  (`test_manifest_covers_all_section_28_types_and_implemented_matches_registry`).
* A manifest-only action type cannot be scheduled: `service.schedule` raises
  `UnsupportedActionError` for anything outside the registry, and a stray row
  of an unimplemented type fails observably as `unsupported_handler` — it can
  never **silently complete**
  (`test_unsupported_actions_fail_observably`).
* No synthetic/test handler exists in the production registry (test registries
  are constructed privately inside tests and never registered anywhere).
* Established alias `HOURLY_CLOCK_OUT_REMINDER → SESSION_REMINDER`: the alias
  is manifest-only, shares the entity type, and `production_registry()` raises
  if an alias is ever registered — equivalent names cannot become separately
  executable operations with independent dedupe. Owner decision O5' (Prompt 16)
  confirms this: `SESSION_REMINDER` is the **only** hourly clock-out reminder
  and Prompt 16 activates its handler; the alias stays permanently `future`.
  Reported semantic conflict: the canonical name is declared with owner `12`
  while the only implementation is Prompt 16's hourly handler; the owner field
  is left untouched (Prompt 12 provenance) and the implementation is recorded
  here instead of renaming a binding action identity.

## 15. Prompt 12 — `REQUEST_EXPIRE` activation

`REQUEST_EXPIRE` moved from manifest-only to **implemented**. It is the only
action Prompt 12 activates; the funding families stay Prompt 14's.

### Identity and deadline

| Property | Value |
| --- | --- |
| Action type | `REQUEST_EXPIRE` |
| Entity type | `job_request` |
| Logical key | `REQUEST_EXPIRE:job_request:{request_id}:v1` |
| Payload | `RequestExpirePayload` — `request_id`, `job_id`, `sent_at`, `deadline` |
| `run_at` | the request's own `expires_at` = `min(sent_at + REQUEST_TTL_SECONDS, first_shift_start)` |
| Generation | `1`; a superseding business transition cancels it instead of bumping it |
| Mode | `TRANSACTIONAL` (Mode A) |

The deadline is the request's authoritative column, not a recomputation, so a
later settings change cannot move an existing offer's deadline.

### Execution order inside the handler

1. lock `jobs`, then `job_requests` (business rows first, D-12-03);
2. `ctx.fence()` — claim currency, lease validity, fencing token;
3. live revalidation: row exists → still `PENDING` → payload `sent_at`/`deadline`
   equal the row → `now >= expires_at` → job matches;
4. write `status = EXPIRED` **only** — no `responded_at`, no `response_seconds`,
   no Honour event;
5. `_close_job_after_request()` — reopen (`REQUEST_CLOSE`) while reopening remains
   valid, otherwise `EXPIRED` via `REQUEST_EXPIRE`;
6. enqueue `request.expired`, plus `job.reopened` or `job.expired`.

### Honest properties (asserted)

* **Due does not mean authorized.** An early scheduler returns
  `noop: deadline_not_reached` and leaves the row `PENDING`.
* **A late scheduler never extends validity.** Once `now >= expires_at` the
  offer is expired even if the action ran an hour late; acceptance is also gated
  at read time, so the window cannot be widened by a stalled worker.
* **No fabricated observation.** Expiry is not a worker response; statistics and
  Honour are untouched (`test_expiry_does_not_rewrite_the_answered_statistic`).
* **No double outcome.** A superseded action is cancelled by the business
  transition and therefore simply not claimable; a surviving claim that finds a
  terminal request is a `noop`. An accept-vs-expiry race produces one terminal
  state and no booking (`test_accept_racing_expiry_commits_exactly_one_outcome`).
* **Manifest-only types stay unexecutable.** `service.schedule` refuses
  `UnsupportedActionError` for `FUNDING_WINDOW_EXPIRE`/`FUNDING_REMINDER`/
  `BOOKING_EXPIRE`, and a stray row of an unimplemented type still fails
  observably as `unsupported_handler`.

### `BOOKING_EXPIRE` vs `FUNDING_WINDOW_EXPIRE` — unresolved, and deliberately not aliased

Both target the same unhappiness (a booking that was accepted but never funded),
but they name different subjects: an unfunded *assignment* versus a *funding
obligation*. `ALIAS_TO_CANONICAL` does **not** list them, because collapsing two
subjects into one identity makes the eventual distinction unrecoverable and would
let a Prompt 14 decision silently reinterpret Prompt 13 rows. Neither is
registered; neither is scheduled. Prompt 14 owns the decision (D-12-10), and the
assignment edge `accepted_awaiting_funding → expired` is already declared in
`FUTURE_ASSIGNMENT_EDGES` with owner `14` so it has a named home.


### Reopen, supersession and the commitment test (final merge gate)

`JOB_EXPIRE` interacts with the request lifecycle in two ways a later prompt must
preserve (D-12-14, D-12-15):

* **Reopen always supersedes.** Rejection, withdrawal and request expiry return
  the listing to `OPEN` via `RequestService._rearm_job_expiry`. The replacement is
  `scheduler.supersede(..., reason="job_reopened")`, which links the replaced row
  through `superseded_by` and writes `cancel_reason` beginning
  `superseded:job_reopened`. When that generation is already terminal the
  replacement is `latest_generation() + 1`. Generation numbers are never
  hard-coded: a hard-coded `2` cancelled the live timer on the second reopen and
  could not recreate it, leaving the listing `OPEN` and unexpirable.
* **A past deadline is never re-armed.** If the recomputed deadline has already
  passed, the reopen closes the listing (`EXPIRED`) through
  `_expire_overdue_listing` instead of scheduling a timer that can never fire.
* **"Commitment" means live.** The handler's refusal probe is
  `pending_request_exists` plus the live assignment, active reservation, escrow
  tranche and work record checks. Terminal requests are history, not obligations:
  treating them as commitments made a listing unexpirable forever.
  `any_request_exists` is retained as the *history* test (one solicitation per
  job/worker, forever, D-12-02).
* **A due claim always leaves the timer armed.** When the handler completes as a
  no-op and finds no pending generation while its payload deadline is still in the
  future, it schedules the next generation with the same payload
  (`_keep_reopened_listing_armed`) rather than dropping the obligation.

### Owner corrections in the manifest

`DISPUTE_DUE_REMINDER` → `17`, `REVIEW_EXPIRE` → `05/06`, `BOOKING_EXPIRE` → `14`
(these were mis-attributed to `12`/`14`). The `SESSION_REMINDER`/`DAILY_SUMMARY`
rows remain Prompt `12`-attributed in §28 and are **not** implemented by this
prompt: they are hourly-work and daily-digest timers over entities Prompt 12
does not own, and activating them would require handlers that write rows no
approved contract defines.

## 16. Prompt 16 — hourly execution timers (`SESSION_REMINDER`, `HOURLY_CLOCK_OUT_OVERDUE`, hourly `NO_SHOW_*`, approval window)

Prompt 16 makes the hourly timers **reachable**. Before it, the handlers existed
but nothing ever scheduled them (audit D-10).

| Trigger | Action | Entity | Deadline |
| --- | --- | --- | --- |
| `schedule_activation` (RECORD_ONLY acceptance / ESCROW funding complete) | `NO_SHOW_REMINDER` | `work_unit` (hourly session id) | snapshot `no_show_reminder_seconds` before the frozen cutoff |
| `schedule_activation` | `NO_SHOW_DECLARE` | `work_unit` (hourly session id) | frozen cutoff (`no_show_declare_seconds` after the scheduled start, capped by the shift end) |
| `schedule_activation` | `SESSION_REMINDER` | `hourly_session` | `scheduled_end_at` (planned clock-out) |
| `schedule_activation` | `HOURLY_CLOCK_OUT_OVERDUE` | `hourly_session` | `scheduled_end_at + CLOCK_OUT_OVERDUE_HOURS` (24h, one constant) |
| `clock_out` | `APPROVAL_REMINDER_12H`, `APPROVAL_REMINDER_22H`, `AUTO_APPROVE` | `work_unit` (hourly session id) | `clock_out_at + 12h / 22h / APPROVAL_WINDOW_SECONDS` |
| wage proposal creation | `WAGE_PROPOSAL_EXPIRE` | `wage_proposal` | `now + WAGE_PROPOSAL_TTL_SECONDS` |

**Inventory reconciliation (Prompt 16 acceptance gate §7).** The table above is now
true of the code, not only of the design: `NO_SHOW_REMINDER` is armed for hourly
sessions (D-16-M — the handler existed but nothing scheduled it). An activated
hourly session therefore carries exactly `NO_SHOW_REMINDER`, `NO_SHOW_DECLARE`,
`SESSION_REMINDER` and `HOURLY_CLOCK_OUT_OVERDUE`; clock-out replaces them with
`APPROVAL_REMINDER_12H`, `APPROVAL_REMINDER_22H` and `AUTO_APPROVE`. The executed
inventory is asserted by
`tests/integration/test_work_hourly_execution.py::test_hourly_timer_inventory_matches_the_documented_contract`,
which also proves that `HOURLY_CLOCK_OUT_REMINDER` is neither registered nor
scheduled.

Rules preserved from Prompt 09/15:

* One action type, one handler. `NO_SHOW_REMINDER`, `NO_SHOW_DECLARE`,
  `APPROVAL_REMINDER_*` and `AUTO_APPROVE` keep the `work_unit` entity and
  dispatch on what the id actually is (an hourly session is a work unit), so no
  second action identity is invented for hourly units.
* The deprecated `HOURLY_CLOCK_OUT_REMINDER` alias is never scheduled, never
  registered and never executed (O5').
* A running action is never cancelled by the transition it is executing:
  `approve` receives `running_action_type` and skips that timer, so a completed
  row can never carry a cancel reason (`ck_scheduled_actions_cancelled_state_coherent`).
* Expiry is written by exactly one durable writer (the timer). The HTTP response
  path refuses an expired proposal **before** mutating, so a `409` can never roll
  back the `EXPIRED` fact (D-15).

## 17. Prompt 17 — dispute timers

`DISPUTE_RESPONSE_DUE` (+24 h), `DISPUTE_SLA_24H`, `DISPUTE_SLA_48H`,
`DISPUTE_SLA_72H` and the daily 17:30 IST `DISPUTE_OVERDUE_DIGEST` are
implemented TRANSACTIONAL handlers in `app/modules/disputes/handlers.py` and
registered in the production registry. Every handler locks the dispute,
fences the claim, and no-ops when the dispute has moved on; silence only
notifies/flags — it never decides. Response-due marks `AWAITING_RESPONSE`
and notifies the counterparty; SLA 24/48 h alert assigned moderators (or all
moderators when unassigned); SLA 72 h escalates and alerts super_admins plus
the assignee; the digest dedupes per business date per admin and stops when
nothing is overdue. `DISPUTE_DUE_REMINDER` is a retired alias mapping to
`DISPUTE_RESPONSE_DUE` and is never scheduled.
