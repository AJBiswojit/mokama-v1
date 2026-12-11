# Jobs (Prompt 10) — creation, editing, cancellation, expiry and visibility

> **Status:** Prompt 10 implements employer job management per `docs/prompts/PROMPT_10.md`,
> Part E2 (state machine), Part G4 (API) and the binding **Part M** V3 contracts.
> Prompt 09 (durable scheduler) is **MERGED**; this prompt consumes it unchanged.
> Migration `b4d19c73ae62` (parent `a7c3f5e82b41`) is the single Alembic head and
> adds **no tables**: the 66-table inventory is unchanged.

## 1. What shipped

| Area | Location |
| --- | --- |
| HTTP boundary (5 routes) | `app/modules/jobs/router.py` |
| Business rules | `app/modules/jobs/service.py` |
| The one job state machine | `app/modules/jobs/state.py` |
| SQL (no rules) | `app/modules/jobs/repository.py` |
| Request/response contracts | `app/modules/jobs/schemas.py` |
| Role/state-aware projection | `app/modules/jobs/masking.py` |
| `JOB_EXPIRE` Mode A handler | `app/modules/jobs/expiry.py` |
| Durable identity + expiry provenance | migration `b4d19c73ae62` |

### Routes

| Method | Path | Auth | Role | Semantics |
| --- | --- | --- | --- | --- |
| `POST` | `/api/v1/jobs` | required | employer | Publish a job as `OPEN`. HTTP-idempotent. |
| `GET` | `/api/v1/jobs/{id}` | required | any | Role-masked detail; unavailable ≡ unauthorized (`404`). |
| `PATCH` | `/api/v1/jobs/{id}` | required | employer (owner) | Edit while `OPEN` and before any request/commitment. `expected_version` required. |
| `POST` | `/api/v1/jobs/{id}/cancel` | required | employer (owner) | Cancel an uncommitted `OPEN` job. |
| `GET` | `/api/v1/me/jobs` | required | any | The caller's own postings, newest first, keyset cursor. |

No browsing, feed, matching or interest endpoint exists: those are Prompt 11.
`WORKER_BROWSE_ENABLED` is untouched.

## 2. What a job is

A job is the employer's advertised offer: trade, work dates, a daily shift, a
pay shape (per-day wage *or* hourly rate + maximum payable hours), a block-level
area, and a free-text address that is **never** disclosed to a non-owner.

Deliberate absences (each is a later prompt's table, not a Prompt 10 column):

* no draft stage — a job is either published (`OPEN`) or never existed;
* no `jobs.payment_mode` — the existing `jobs.funding_plan`
  (`full_upfront` / `per_day_tranche`) is the money shape;
* no `assigned_worker_id` — assignment is `booking_assignments`, owned by
  Prompts 12/14;
* no cancellation fee, penalty, refund or payment of any kind.

### Creation, in order (one transaction)

1. Authenticate (`401` before anything else) and re-read authority **under a
   row lock**: account status, employer role status, profile completeness,
   adult eligibility, current consents.
2. Validate the terms against live reference data (`active trade`, the
   state → district → block chain) and live settings
   (`MAX_JOB_SPAN_DAYS`, `WAGE_SANITY_MAX_PAISE_PER_DAY`).
3. Allocate `JOB-YYYY-NNNNNN` from the global `jobs_code_seq` (IST year, no
   yearly reset, never truncated: `jobs.code` is `String(32)`).
4. Insert the job as `OPEN`, `version = 1`, `last_activity_at = now`.
5. Append the immutable `job_status_events` creation row (durable
   `occurrence_key` = `job:{id}:create:v1`).
6. Increment `employer_profiles.jobs_posted` (once per logical job; rolls back
   with the transaction; survives cancel/expiry; never affects Honour).
7. Schedule the `JOB_EXPIRE` action **in the same transaction** as the job.

### Validation matrix

| Field | Rule | Rejection |
| --- | --- | --- |
| `title` | 5–100 chars, must contain a non-space | `422` (schema) |
| `description` | 10–2000 chars | `422` (schema) |
| `trade_id` | must exist and be active | `422 invalid_or_unknown_trade` |
| `start_date` | not before today in Asia/Kolkata | `422 date_in_past` |
| first shift | must not already have begun (IST) | `422 job_already_started` |
| `end_date` | `>= start_date` | `422` (schema) |
| span | inclusive days `<= MAX_JOB_SPAN_DAYS` (default 30) | `422 job_span_exceeds_maximum` |
| `shift_end_time` | later than `start_time`, same local day | `422` (schema) |
| per-day wage | integer paise, `> 0`, `<= WAGE_SANITY_MAX_PAISE_PER_DAY` | `422 wage_required` / `wage_exceeds_sanity_cap` |
| hourly terms | `rate > 0`, `max_hours > 0` | `422 hourly_terms_required` |
| hourly duration | payable hours must fit inside the shift | `422 max_hours_exceeds_shift` |
| hourly sanity | `rate × max_hours <= WAGE_SANITY_MAX_PAISE_PER_DAY` (exact `Decimal`, never rounded) | `422 hourly_wage_exceeds_sanity_cap` |
| location chain | block ∈ district ∈ state | `422 invalid_location_chain` |
| pay shape | daily and hourly terms are mutually exclusive | `422` (schema) |

The wage cap is a **sanity bound** against typos and abuse, not a statutory
floor and not legal advice. No wage policy is invented here.

### Server-derived only

`status`, `code`, `employer_id`, `employer_profile_id`, `is_hidden`,
`version`, timestamps and assignment fields are never accepted from a client:
the request models use `extra="forbid"`, so an attempt is a clean `422` rather
than a silent override.

## 3. The state machine (`jobs/state.py`)

Prompt 10 owns exactly four edges:

```
(none) -> OPEN        employer creation
OPEN   -> OPEN        authorized employer edit (new version, new history row)
OPEN   -> CANCELLED   authorized employer cancellation
OPEN   -> EXPIRED     JOB_EXPIRE scheduler handler
```

Every other Part E2 edge is declared in `FUTURE_EDGES` with its owning prompt and
is **refused** with `409 INVALID_STATE_TRANSITION` carrying
`boundary: "future_prompt_owned"` and `owner_prompt`. Nothing is stubbed to
succeed. No module other than `jobs/service.py` and `jobs/expiry.py` writes
`jobs.status`, and both go through `state.edge_for`.

Each authorized transition writes exactly one immutable `job_status_events` row
with a business-derived `occurrence_key` (`job:{id}:{transition}:v{version}`),
so a duplicate attempt cannot manufacture a second history entry.

## 4. Editing

* Requires ownership, `OPEN`, and `expected_version` equal to the stored
  `version`; a stale value is `409 version_conflict` carrying `current_version`.
* Refused (`409`) once **any** request row exists (`job_has_requests`,
  Prompt 11) or once an assignment, active reservation, escrow tranche or
  recorded work exists (Prompt 12/14/15) — rechecked under the job row lock.
* Field allowlist: `title`, `description`, `trade_id`, dates, shift times, pay
  terms, location chain, `address_text`, `pincode`, `funding_plan`.
  `job_type` is **not** editable: switching between daily and hourly terms after
  publication would rewrite the shape of an advertisement others may have read.
* A **no-op** edit (every supplied value already stored) changes nothing: no
  version bump, no history row, no activity refresh, no rescheduled timer. It
  returns `200` with `changed_fields: []`.
* A substantive edit bumps `version`, refreshes `last_activity_at` (qualifying
  activity) and supersedes the expiry generation — see §6.
* Accepted snapshots are never rewritten: `booking_assignments.terms_snapshot`
  is immutable by database trigger and Prompt 10 does not touch it.

## 5. Cancellation

`POST /jobs/{id}/cancel` with an allowlisted `reason_code`
(`no_longer_needed`, `plans_changed`, `found_worker_elsewhere`,
`entered_in_error`, `other`). It is **not** a deletion: the job row, its history
and its code survive; `cancelled_by`, `cancel_reason`, `cancelled_at` are set,
the version is bumped, a `CANCELLED` history row is appended, the `JOB_EXPIRE`
action is cancelled in the same transaction, and the `job.cancelled`
notification intent is enqueued through the outbox (`origin = "employer"`).

Refusals, all structured `409` with a machine-readable `reason`:

| Situation | Reason | Owner |
| --- | --- | --- |
| money exists (any escrow tranche) | `cancellation_requires_settlement` | 14 |
| recorded/earned work | `job_has_work_records` | 15 |
| published request rows | `job_has_requests` | 11 |
| any assignment row | `job_has_assignment` | 12 |
| active reservation | `job_has_active_reservation` | 12 |
| not `OPEN` | `job_not_open` | — |
| caller is a worker | `worker_cancellation_not_supported` | 12 |

`cancel_with_settlement(job, actor)` is the documented forward hook: Prompt 10
has no ledger, so it **refuses** every job with funded or recorded money rather
than inventing a refund, fee or penalty. Prompt 14 completes it.

Order matters and is deliberate: money is checked before the assignment that
carries it, so the settlement hook is reachable instead of being shadowed by the
less specific `job_has_assignment`.

A cross-owner cancel is byte-identical to cancelling a job that never existed
(`404`), so the endpoint cannot be used to probe another employer's postings.

## 6. Expiry (`JOB_EXPIRE`)

Authoritative deadline (exact instants, never "sometime that day"):

```
start_date_deadline = local midnight after start_date        (Asia/Kolkata)
idle_deadline       = (last_activity_at or created_at) + JOB_IDLE_EXPIRY_DAYS
expiry_deadline     = min(start_date_deadline, idle_deadline)
```

* `MAX_JOB_SPAN_DAYS` bounds work duration only; it is **not** an expiry bound.
  `JOB_IDLE_EXPIRY_DAYS` (default 30) is the separate, registered idle interval.
* Qualifying activity = creation plus **substantive** authorized edits. Reads,
  listings, scheduler ticks, retries, failed operations and idempotent replays
  never refresh it. Legacy rows with no recorded activity fall back to
  `created_at`; no historical activity is fabricated.
* The action payload carries provenance: `job_id`, `start_date`, `deadline`,
  `activity_anchor`. The handler revalidates all four against the live job.

Handler contract (Mode A, business row locked **before** the fence):

1. lock `jobs` row, then `ctx.fence()` (rejects a stale/cancelled/superseded/
   expired lease);
2. `409`-free safe no-ops when the job is missing (`job_missing`), no longer
   `OPEN` (`state_moved_on`), the dates/anchor no longer derive the scheduled
   deadline (`deadline_superseded`), or `now < deadline`
   (`deadline_not_reached`);
3. `outstanding_commitment` when any request, assignment, reservation, tranche
   or work row exists — an obligation is never expired out of existence;
4. only then: `OPEN → EXPIRED`, version bump, immutable history row
   (`occurrence_key = job:{id}:expire:v{n}`, `actor_type = "system"`), and one
   outbox intent `job.expired` with `origin = "expiry"`, then complete the
   action — all in the caller's transaction.

**A no-op is not a failure.** The handler completes the claim with
`result = {"noop": "..."}` and writes no history and no notification.

**Lock ordering.** Eligibility and mutation authorization take the authority
rows in the fixed order `users → user_roles → employer_profiles`; the expiry
handler locks the `jobs` business row first, then validates its fence. Two
concurrent flows therefore serialize instead of deadlocking: a job mutation
holds the authority row while it works, and a concurrent authority change
blocks until the mutation's transaction ends. Both interleavings are proven
against real PostgreSQL row locks in `tests/integration/test_jobs_lifecycle.py`
(`test_concurrent_suspension_committing_before_authorization_rejects_the_mutation`
and `test_mutation_authority_locks_serialize_a_concurrent_suspension`).

## 7. Deadline changes and supersession

Only one `JOB_EXPIRE` generation may be active per job
(`uq_scheduled_actions_active_entity`, `status IN ('pending','running')`).

* **Pending** generation → `supersede`: generation + 1, the old row is cancelled
  with `superseded_by` set, identity preserved.
* **Running** (already claimed) generation → `cancel` + schedule the next
  generation in the same transaction. Superseding a claimed row is impossible by
  design, and *returning early instead* would leave an `OPEN` job with no expiry
  timer at all. The stale worker's fence then rejects it before any business
  write, so exactly one authorized outcome commits.

## 8. Visibility and masking

`masking.project()` returns plain allowlisted dictionaries; no endpoint can
serialize an ORM object, so a future column cannot leak by default.

| Reader | Sees |
| --- | --- |
| Owner | Everything of theirs: address, pincode, version, cancellation fields, `is_hidden`, activity provenance. |
| Assigned worker | Public terms + block-level area (`precision = "block"`), no address, no pincode, no phone, no moderation field. |
| Any other worker (job not yet held) | Same public projection. |
| Any other employer / missing job / hidden job | `404`. |

Rules enforced and tested:

* phone numbers are **never** returned by any job endpoint — no contact field
  is projected at all;
* the exact address and pincode are owner-only in Prompt 10. Post-booking
  disclosure requires the authoritative assignment that Prompts 12/14 own, so it
  is not inferred from a status string or a client assertion here;
* `is_hidden` jobs are owner-only. The admin toggle belongs to Prompt 18; Prompt
  10 already respects the flag;
* booked-party status is derived from the `booking_assignments` row, never from
  `jobs.status`;
* `GET /me/jobs` returns only the caller's own jobs; a worker-only account gets
  an empty page (truthful, and reveals nothing about other accounts).

## 9. Durable identity vs HTTP idempotency (honest boundary)

Two different mechanisms, with different lifetimes:

| Mechanism | Scope | Lifetime | Guarantees |
| --- | --- | --- | --- |
| `Idempotency-Key` (Prompt 01) | one authenticated caller + one route + one request fingerprint | `IDEMPOTENCY_TTL_SECONDS` (default 24 h) | replay returns the stored response, never a second job |
| `occurrence_key` + `jobs.code` | the business record | forever | unique history row, unique job code |

Inside the idempotency window a retried `POST /jobs` returns the **same** job
(with its code). Beyond the window the replay record is gone and a retry creates
a second job — the durable guarantee is that codes and history rows remain
unique, not that a late duplicate is silently merged. Same key with a different
body is `409 IDEMPOTENCY_KEY_REUSED`.

## 10. Database objects (migration `b4d19c73ae62`)

| Object | Purpose |
| --- | --- |
| `jobs_code_seq` (sequence) | Global monotonic `JOB-YYYY-NNNNNN` allocator. No yearly reset, no truncation, gaps acceptable. `GRANT USAGE` to `mokama_app` only (`setval`/`ALTER` denied). |
| `job_status_events.occurrence_key` + partial unique index | Durable, caller-independent transition identity. |
| `jobs.last_activity_at` | Qualifying-activity provenance for the idle rule. Legacy rows stay `NULL`. |
| `ix_jobs_employer_created` | Keyset support for `(employer_id, created_at DESC, id DESC)`. |
| `ck_jobs_days_count_matches_span` | A per-day job's `days_count` must equal its inclusive date span. Existing rows are inspected first; the migration **refuses** (naming the count) rather than rewriting historical terms. |

Downgrade refuses while any Prompt 10 durable information would be discarded
(generated codes, occurrence keys, activity provenance).

## 11. Evidence

| Suite | What it proves |
| --- | --- |
| `tests/integration/test_jobs_lifecycle.py` (38) | auth/eligibility matrix, validation matrix, creation effects, edit versioning/no-op/allowlist, cancellation + settlement refusal, worker-cancel refusal, HTTP replay, 8-way concurrent creation, deadline arithmetic; plus the acceptance-evidence closure: two real 2-connection concurrency interleavings against PostgreSQL row locks (§5), HTTP idempotency expiry and durable-event independence (§7), activity-provenance non-refresh (§8), complete creation rollback when expiry scheduling fails (§11A), cancellation rollback when the notification intent fails (§11C), and log/diagnostic confidentiality (§15) |
| `tests/integration/test_jobs_masking.py` (5) | owner/worker/stranger visibility, hidden-job isolation, assignment-derived recognition, listing pagination and cursor binding, status filters |
| `tests/integration/test_jobs_expiry.py` (17) | expiry end-to-end, `deadline_not_reached`, `state_moved_on`, `outstanding_commitment`, cancelled job, stale generation after edit, idle refresh, no-op edit, production registry; plus the acceptance-evidence closure: the independent start-date boundary at exact FrozenClock borders (§9), the `job_missing` / `deadline_superseded` (×3 facts) / `state_moved_on` safe no-ops (§10), all-or-nothing Mode A through the completion-persistence boundary (§11B), expiry rollback when the notification intent fails (§11C), and real OutboxPublisher materialization of `job_cancelled` + `job_expired` (§12) |
| `tests/integration/test_jobs_grants.py` (6) | the real `mokama_app` role runs create/read/edit/list/cancel/expiry/outbox; `job_status_events` UPDATE/DELETE/TRUNCATE all denied with the original records surviving; sequence `USAGE` without `setval`; the whole `JOB_EXPIRE` lifecycle (create → claim → Mode A → fence → transition → history → outbox → completion → publisher → dedupe) through the restricted runtime engine with the ten outbox lifecycle grants re-verified unchanged |
| `tests/unit/test_jobs_state_machine.py` (18) | every allowed edge resolves, every other `(transition, status)` is refused, future edges name their owner, occurrence keys are stable and bounded |
| `tests/integration/test_migrations.py` (7 Prompt 10 cases) | objects exist at head, sequence monotonic, `days_count` CHECK enforced by the database, guarded downgrade, clean downgrade shape; plus the acceptance-evidence closure: the one-million sequence milestone through the real `JobService.create` path (`JOB-2027-1000000`, capacity, IST year, DB uniqueness, documented gap-on-rollback) and the permanent legacy-collision regression (upgrade from `a7c3f5e82b41` with `JOB-2025-000042` / `JOB-2024-000007` / `LEGACY-1` preserved, `last_activity_at` NULL, sequence seeded above 42, no collision) |

Measured on this branch: **974 passed, 0 skipped** (491 unit, 483
integration), 88.16% total coverage (floor 85%). Job module coverage
(reported, no arbitrary threshold): `state.py` 100%, `router.py` 96%,
`masking.py` 96%, `schemas.py` 92%, `service.py` 91%, `repository.py` 88%,
`expiry.py` 89%.

Synthetic fixtures used **only** for negative paths, and never presented as live
flows: `job_requests` rows (Prompt 11) and `booking_assignments` /
`work_days` / `escrow_tranches` rows (Prompts 12/14/15) inserted as SQL to prove
that edit and cancel refuse them.

The acceptance-evidence closure above is test-only: it introduces no runtime
feature, business rule, dependency or schema change (66 tables, head
`b4d19c73ae62`, `orjson` absent). It closes the evidence gaps identified after
the unauthorized self-merge of Prompt 10 PR #12 — that incident is recorded on
the PR itself and is not re-narrated here.

## 12. Limitations and forward dependencies

* No matching, feed, worker interest, request, booking, funding, release,
  attendance, work execution, dispute or moderation-endpoint work exists here.
* `cancel_with_settlement` is a **refusal** until Prompt 14.
* Post-booking contact/address disclosure belongs to Prompts 12/14.
* Cancellation notifications reuse `job_cancelled` with an `origin` parameter so
  a genuine employer cancellation reads differently from an automatic expiry
  (`job_expired`), which is never described as an employer cancellation. No new
  Honour event and no worker penalty is produced.
* No fee, penalty, refund or payment exists on any Prompt 10 path.
* `POST /jobs/{id}/cancel` by a worker is a documented `409`
  (`worker_cancellation_not_supported`), not a silent employer path.
* In the acceptance-evidence closure suite, the `job_missing` and
  `state_moved_on` no-op branches are constructed with guarded owner SQL:
  no current application path can leave those states behind (deleting a job is
  impossible; `OPEN → REQUEST_PENDING` is Prompt 11's future flow and does not
  coordinate with the expiry action). The tests say so in their docstrings and
  assert the committed, persisted outcomes — they are documented forward
  dependencies, not live flows.
* The atomic-failure regressions inject exactly one failure at the documented
  boundaries — the Mode A completion-persistence step (`complete_locked`) and
  the handler's mandatory outbox-intent write — and only for the job's own
  claim; every surrounding operation is the real code on real PostgreSQL.
* Rolled-back job-code allocations leave sequence gaps by design: identifiers
  are unique, not gapless. The one-million-milestone test asserts the gap.
* The closure suite exposed **no new runtime defects**: every injected failure
  behaved exactly per the approved failure contract (full rollback at
  completion/intent boundaries, recoverable claims, single committed retry).

---

# Prompt 12 extension: requests and booking

Prompt 12 does not replace anything here. It adds the *request* lifecycle on top
of the job state machine implemented in `app/modules/requests/` and extends the
job edge table in `app/modules/jobs/state.py` (`PROMPT_12_EDGES`).

## 13. Job edges Prompt 12 adds

| From | To | Transition | Actor |
| --- | --- | --- | --- |
| `OPEN` | `REQUEST_PENDING` | `REQUEST_SEND` | employer |
| `REQUEST_PENDING` | `OPEN` | `REQUEST_CLOSE` | employer / system |
| `REQUEST_PENDING` | `EXPIRED` | `REQUEST_EXPIRE` | system |
| `REQUEST_PENDING` | `BOOKED` | `RECORD_ONLY_BOOK` | employer |
| `REQUEST_PENDING` | `CANCELLED` | `CANCEL` | employer |

`REQUEST_PENDING → ACCEPTED_AWAITING_FUNDING` stays in `FUTURE_EDGES` (owner
`14`): ESCROW acceptance is refused by name until the funding lifecycle exists.

`REQUEST_CLOSE` and `REQUEST_EXPIRE` are distinct edges even where they share a
target state, because they encode *different reasons*: "the offer ended, reopen
the listing" versus "the listing's own validity ran out". Which one applies is
decided by whether the first shift has already begun, never by the caller.

## 14. What a request does to the listing

* Sending the **first** offer moves the listing to `REQUEST_PENDING` and schedules
  `REQUEST_EXPIRE` at the request's deadline. The listing is now unlisted from
  discovery (the `OPEN` filter) and refuses further offers.
* **Reject, withdraw, expire** all close the offer through
  `_close_job_after_request`: while the listing is still valid (first shift not
  started, expiry deadline not passed, no active assignment) it returns to `OPEN`
  and a fresh `JOB_EXPIRE` generation is armed; otherwise it becomes `EXPIRED`
  and emits `job.expired`.
* **Accept (RECORD_ONLY)** moves the listing to `BOOKED` and records the
  `RECORD_ONLY_BOOK` transition with the assignment id in the meta.
* **Cancel** from `REQUEST_PENDING` withdraws the pending request in the same
  transaction (see §15).

## 15. Cancellation now covers `REQUEST_PENDING`

`JobService.cancel()` accepts `OPEN` **or** `REQUEST_PENDING`. In
`REQUEST_PENDING` it additionally:

1. withdraws the single pending request (`PENDING → WITHDRAWN`, no
   `responded_at`/`response_seconds`, so the worker is never measured for a
   cancellation they did not choose);
2. cancels the request's `REQUEST_EXPIRE` action;
3. enqueues `request.withdrawn` so the worker learns their offer is gone.

All of it is one transaction: there is no window in which a worker holds an offer
to a cancelled listing, and no window in which the request is withdrawn but the
job is not cancelled.

## 16. Editing is still refused while a request exists

Prompt 10 already refuses `EDIT` unless the job is `OPEN`. Prompt 12 reuses that
unchanged, which is what makes the offered snapshot trustworthy: while an offer
is outstanding the terms cannot move, and after acceptance the immutable
snapshot is the contract. `verify_offer_matches_job()` re-checks the live row at
acceptance anyway (defence in depth against a restored or hand-edited database).

## 17. Listing reads after Prompt 12

`GET /api/v1/jobs/{id}` and `GET /api/v1/me/jobs` now legitimately return
`REQUEST_PENDING` and `BOOKED`, and both routes accept those values in their
status filters. No masking change was needed: the request/assignment detail lives
on `/me/requests`, not on the public listing.

## 18. Limitations

* A listing can hold **at most one outstanding request** and at most one active
  assignment. That is a deliberate single-worker model for Prompt 12; multi-worker
  listings would need a quantity concept that no approved contract defines.
* The listing cannot be re-offered to a worker who already has a terminal
  request for it (D-12-02). A new attempt means a new listing.
* `BOOKED` listings cannot yet be cancelled or completed here — those edges belong
  to Prompts 14-16 and are refused by name.
