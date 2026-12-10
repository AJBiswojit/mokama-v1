# Scheduler (Prompt 09) — design, contracts, and evidence

> **Status:** Prompt 09 implements the durable scheduler infrastructure per
> **Part M8** (binding) and **Part E11** (algorithm), plus the owner's binding
> approval corrections. This document describes the shipped code. Prompt 08
> (Honour chain verification) is **MERGED** and its `run_verification` is the
> `HONOUR_VERIFY` handler.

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
from unfenced Mode A handlers. All lock acquisitions use a **5 s** statement
timeout (`statement_timeout=5000ms`); deadlock/lock-timeout failures map to the
`transaction_conflict` error contract, and only fully rolled-back operations are
retried (bounded).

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

## 7. Execution modes

* **Mode A — single owning transaction** (`HandlerContext`): fence + business
  locks + live revalidation + transition + audit + outbox + completion in one
  transaction; any failure rolls back the business effect (the attempt remains
  consumed). Used by: `APPROVAL_QUEUE_SLA_20H/_24H`, `OTP_LOG_PURGE`,
  `RETENTION_JOBS`.
* **Mode B — self-managed, replay-safe only** (`SelfManagedContext`):
  `HONOUR_VERIFY` and `LEDGER_VERIFY`. Handlers commit their own durable
  effects and use the **replay-stable state map** (persisted in
  `scheduled_actions.result.state.done_operations`, saved on completion and on
  every retryable failure): each business operation (one finding, one
  verification run) is marked done under a deterministic key as it commits, so
  a crashed run resumes at the first unfinished operation and never duplicates.

## 8. Handlers (production registry: exactly these six)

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
  a bare heartbeat task cannot mask a dead scheduler.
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
   names (mandatory) alongside the Part M8 narrative timer-table names. Where
   both exist for one business timer (e.g. `SESSION_REMINDER` vs
   `HOURLY_CLOCK_OUT_REMINDER`), the §28 name is canonical for future handlers;
   reconciliation lands with the owning prompts (11–14).
3. Period-based recurring types (provider reconcile, interest) are declared
   but not materialized until their owners define period semantics.
4. `test_ledger_verify` exercises finding handling/dedupe/replay with stable
   synthetic findings; the F7 SQL itself compiles against the real schema and
   runs every tick (empty result on empty ledger). Full-chain ledger fixtures
   arrive with Prompt 11.
5. Odia/Hindi template translations are English strings (existing pattern);
   translation can be a follow-up localization task.
