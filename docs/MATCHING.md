# Matching (Prompt 11)

Discovery and matching on the V3.1 marketplace: candidate search, the E12
ranking with the M6 fairness correction, automatic match blasts after job
creation, the worker job feed, and job interest. This document is the operating
reference; the binding contracts live in `docs/guide/PART_M_v3_contracts.md`
(§§16–17, 22–23), `PART_E_state_machines_rules.py` (E8, E11, E12), and the
approved resolutions U-1..U-12 recorded in `docs/DECISIONS.md` (D-11-xx).

## 1. Endpoint surface (exactly six)

All responses are the shared page envelope `{items, next_cursor, has_more,
limit}`; cursors are HMAC-signed and bound to their filter payload, sort and
caller (the `CursorCodec` from Prompt 08). Mutations run through the shared
HTTP idempotency contract (`Idempotency-Key`).

| Endpoint | Auth | Notes |
| --- | --- | --- |
| `GET /api/v1/workers/search` | employer | Scored candidate search. Never exposes the score breakdown. `available_only` defaults to **true**; it filters *directory* search only (D-11-17). |
| `GET /api/v1/admin/workers/search` | admin (REVIEWER+) | Mirror with `score_breakdown` per row; explicit filters only (no employer-profile anchoring); same `available_only` default of true. |
| `GET /api/v1/jobs/feed` | worker | Eligible jobs for the worker's district; gated by `WORKER_BROWSE_ENABLED`. |
| `POST /api/v1/jobs/{job_id}/interest` | worker | Express interest; idempotent; gated by `WORKER_BROWSE_ENABLED`. |
| `DELETE /api/v1/jobs/{job_id}/interest` | worker | Withdraw. **Never** gated by browsing. |
| `GET /api/v1/jobs/{job_id}/interests` | owning employer | 404 for a missing job *or* a caller who does not own it. |

`POST /api/v1/jobs` is externally unchanged; it gains only the atomic
`MATCH_BLAST` scheduling trigger inside the creation transaction (§5).

## 2. Eligibility (before any ranking)

A worker enters any candidate set only when **all** of the following hold
(`discovery/eligibility.py`, mirrored in SQL predicates):

- account active, not banned/deleted; worker role `active`;
- `adult_eligibility_status` independently verified or self-declared;
- worker profile complete (completeness ≥ 80) and not deleted;
- both required consents (`terms`, `privacy_notice`) current — the SQL bulk
  predicate binds the exact `(version, digest)` values `consent_is_current`
  enforces, so the two gates cannot drift;
- no blocking relation with the viewing/acting party (user blocks are
  bidirectional);
- effective availability true at read time (`is_available` and not past
  `available_updated_at + AVAILABILITY_TTL_SECONDS`);
- for job-scoped sets: the requested trade matches an active trade, no
  existing request/interest/blast for that job, and no overlapping active
  booking reservation or assignment (Prompt 12 owns those rows — the exclusion
  contract is real, synthetic fixtures only).

Job-level interest eligibility (`job_interest_eligible`) is shared by search,
feed, interest POST and blast execution: job `OPEN`, not hidden, visibility not
expired, and the first shift has not begun — `now < start_date @ start_time`
compared as an instant in `Asia/Kolkata`, the same rule Prompt 10 creation
enforces (D-11-15). A later shift **today** therefore stays discoverable; the
earlier "future calendar date" reading was an unapproved same-day restriction.
Start-date expiry remains a separate, later boundary (following local
midnight).

## 3. Ranking (E12 + M6)

`score = clamp(35·honour/100 + 25·proximity + 20·reliability + 10·response_speed
+ 10·min(max(experience_years, 0), 10)/10 + 5·[jobs_completed < 3], 0, 100)`

- proximity (U-3/U-4): block 1.0, pincode 0.7 (validated 6-digit equality
  only — missing or malformed pincodes never match), district 0.6, else 0.2.
  Job-scoped searches anchor on the job's location; general employer searches
  anchor on explicit filters then the employer's own profile; the admin mirror
  anchors on explicit filters only.
- reliability (U-1): `(completed + 2)/(completed + no_shows + 4)` over
  non-reversed Honour findings in the rolling 90-day window. The `no_responses`
  denominator is dropped (M6).
- response speed (U-7): answered-only; 1.0 at ≤180 s, 0 at ≥600 s, linear in
  between; unknown 0.5.
- newcomer boost: +5 when `jobs_completed < 3`.
- The SQL `_score_expression` mirrors the Python operation order
  (SQL↔Python parity is a test invariant).
- Deterministic ordering: score DESC, `updated_at` DESC, user id ASC.
- The 0.7 pincode factor never bypasses same-district blast priority (§4).

## 4. Match blast tiers (M6)

Blast selection is tier-first: **block > district > pincode-outside-district**;
the score only orders *within* a tier. Pool size ≤ `MATCH_BLAST_SIZE × 5`
examined candidates. There is no nationwide fallback and no invented
geographic adjacency. `available_only=false` widens *directory* search only: it
never admits unavailable workers into blast selection or into job-scoped
eligible-candidate sets, which always require effective availability
(D-11-17).

## 5. Automatic match blast (durable, Mode A)

Job creation schedules exactly one `MATCH_BLAST` inside the creation
transaction with the business identity `MATCH_BLAST:job:{job_id}:v1`
(generation 1 per job; duplicate create signals are a no-op). The handler
(`discovery/handlers.py` → `DiscoveryService.execute_match_blast`) is the
canonical Mode A shape (lock chain → `ctx.fence()` **last** → revalidate →
mutate + outbox → `ctx.done`):

1. lock the employer chain (Prompt 10 order), then the job row;
2. revalidate job eligibility (E8, including the first-shift instant gate);
3. build the bounded tiered pool, lock every pool chain in ascending user-id
   order (§23), then fence;
4. revalidate under the locks: role/consent/availability, the IST-day blast
   quota (`MATCH_BLASTS_PER_WORKER_PER_DAY`, skip + backfill), tier from the
   locked profile;
5. persist `match_blasts` rows in selection order (UNIQUE (job, worker)) plus
   one outbox event per recipient (`match_blast.new_job:{job}:{worker}`).

The engine routes business claims to this handler through the same declarative
`refresh_visibility_registry` path as JOB_EXPIRE — the core engine never names
a business handler. Obsolete executions (`cancelled` jobs, superseded
generations, anchor mismatch) are explicit no-ops. Job cancellation cancels
**both** `JOB_EXPIRE` and `MATCH_BLAST` ("job_cancelled").

## 6. Interest, quota and batching

`POST /jobs/{id}/interest` (U-9): lock job → worker chain; idempotent when
already `ACTIVE` (no event, no quota); otherwise one `JobInterest` row plus one
append-only `JobInterestEvent` occurrence (`NULL→ACTIVE` or
`WITHDRAWN→ACTIVE`). Reactivation is allowed while the job is eligible;
terminal-job interests are inert. The ack is `{job_id, status, is_available}`;
availability is **not** required to express interest.

Quota: activations consume `INTERESTS_PER_WORKER_PER_DAY` per IST day counted
from the event history under the worker chain lock; withdrawal never refunds
and replay never consumes; over-limit raises
`ValidationFailed{reason: interest_daily_quota_reached}`.

Batching (U-10, plain `[t0, t0+600s)` windows): the first three distinct
first-timers in a window each publish one individual `interest.received`
intent; a fourth distinct first schedules exactly one durable
`INTEREST_BATCH_SUMMARY` (entity `interest_window`, entity id = uuid5 of
`(job, window_start)`) at the window end; later in-window events add nothing.
The summary handler emits `interest.batch_summary:{job}:{epoch}` with
`count = distinct_firsts − 3`; `0` is an explicit no-op and a non-`OPEN` job
never receives an obsolete alert.

## 7. Availability expiry (U-2)

`available_until = available_updated_at + AVAILABILITY_TTL_SECONDS` (86400).
Each refresh supersedes the pending generation (cancelled + linked,
D-09-01); disabling availability cancels it immediately. The
`AVAILABILITY_EXPIRE` handler (identity
`AVAILABILITY_EXPIRE:worker_availability:{worker_profile_id}:v{gen}`) clears
only `is_available` and only when the anchor still matches — never an Honour
event. A superseded/claimed generation fails its fence (StaleClaimError).
`effective_available` is authoritative at read time everywhere.

## 8. Privacy

The employer/candidate representation is an allowlist only
(`discovery/masking.py`): `worker_user_id`, `display_name`, `photo` (the
approved `photo_file_id` reference only — never storage keys or URLs),
`area` (district/block names), active `trades` (with `is_primary`),
`experience_years`, `honour` (`score`, `label`), `jobs_completed`,
`is_available`. User blocks exclude bidirectionally in every listing. Feed
rows project through the jobs mask (owner, area, wage, dates/times,
proximity) plus `currently_eligible`; interests show each worker's
*current* eligibility. Score breakdowns exist only on the admin mirror;
ordinary user responses never contain them, and support access to admin
matching debug is denied.

## 9. Legacy-job reconciliation (explicitly authorized runs only)

`DiscoveryService.run_legacy_reconciliation` schedules `MATCH_BLAST` for at
most 20 eligible legacy jobs per explicitly authorized invocation,
oldest-first, reusing the same `MATCH_BLAST:job:{job_id}:v1` identity and
passing `job_created_at` as the anchor (never backfilling `created_at`, never
fabricating history, never resetting quotas). There is no startup backfill and
no public backfill endpoint; the reconciliation only *schedules*, it never
executes blasts inline.

## 10. Settings

| Key | Default | Meaning |
| --- | --- | --- |
| `WORKER_BROWSE_ENABLED` | `false` | Gate for the feed and new interest (withdrawal always works). |
| `AVAILABILITY_TTL_SECONDS` | `86400` | Availability freshness window (U-2). |
| `MATCH_BLAST_SIZE` | `5` | Recipients per job blast. |
| `MATCH_BLASTS_PER_WORKER_PER_DAY` | `5` | IST-day blast quota per worker. |
| `INTERESTS_PER_WORKER_PER_DAY` | `20` | IST-day activation quota per worker. |

Unsupported action types (`MATCH_AUTOEXPIRE`, `INTEREST_PAYOUT`,
`FUNDING_DEADLINE`) are never registered or activated.
