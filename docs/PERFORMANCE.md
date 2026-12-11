# Performance (Prompt 11)

Query-plan evidence and the performance posture of discovery and matching.
Evidence is produced against real PostgreSQL 16 with the migration's indexes
in place (the EXPLAIN assertions live in
`tests/integration/test_discovery_auth_privacy_deployment.py` and run in CI).

## 1. Indexes introduced by migration `e91f4d0a72c3`

| Index | Table | Supports |
| --- | --- | --- |
| `ix_job_interest_events_worker_time` | `job_interest_events` | The IST-day activation quota count and every window walk: `(worker_id, created_at)`. |
| `ix_honour_events_reliability_window` | `honour_events` | The E12 reliability window scan: `(created_at)` partial/plain range access over the 90-day non-reversed findings. |
| `ix_job_interest_events_job_created` | `job_interest_events` | Per-job interest history (`GET /jobs/{id}/interests` accounting). |
| `uq_job_interest_events_identity` | `job_interest_events` | Append-only occurrence identity. |

Both index families are proven with `EXPLAIN` in the deployment test: the
honour window query plan reports an index scan on
`ix_honour_events_reliability_window`, and the activation-count plan reports
`ix_job_interest_events_worker_time`.

## 2. Candidate search shape

One SQL statement builds the candidate set: eligibility predicates (including
the consent "latest row" semi-joins, block relations and booking overlap) and
the score expression are evaluated in the database, ordered
`(score DESC, updated_at DESC, user_id ASC)` and limited before the Python
decoration/masking pass. The SQL `_score_expression` is written to mirror the
Python `ranking.breakdown` operation order exactly, so SQL ordering and
Python breakdowns agree (a tested invariant).

- The reliability window is aggregated once per query into a small
  `(user_id, completed, no_shows)` CTE joined on `true()` — no N+1 Honour
  lookups per candidate.
- Trades/area names are fetched in one batched pass in `_decorate`.
- Blast pre-selection pools at most `MATCH_BLAST_SIZE × 5` rows; the quota and
  eligibility rechecks run under the worker chain locks only for that bounded
  pool.

## 3. Cursor pagination

`CursorCodec` (HMAC-SHA256, TTL-bound) pins `(sort, filters-hash, caller)` in
the cursor payload; decoding with a different filter payload is rejected
(`cursor_filter_mismatch`) and a sort mismatch is a 400. Offset-free paging
keeps deep pages O(limit); page reads use the same composite ordering as the
index-friendly `ORDER BY`.

## 4. Write paths

- Job creation schedules `JOB_EXPIRE` + `MATCH_BLAST` in the same transaction
  as the job row — one extra insert each, no polling.
- Interest POST inserts at most one `job_interestes` row mutation and one
  `job_interest_events` append plus the batching decision (one window walk
  bounded by `start_floor = now − 600s`).
- The blast handler locks only the bounded pool (ascending user-id order) and
  fences after the locks (§23); obsolete claims are no-ops without writes.
- Availability expiry is a single-row conditional update.

## 5. Known costs / limits

- The consent semi-join per candidate is the heaviest predicate; it is
  required for exactness and is covered by the existing identity indexes
  (`consents (user_id, role, consent_type)`).
- The reliability window CTE scans 90 days of `honour_events`; the new
  `ix_honour_events_reliability_window` bounds that scan to the window.
- `GET /jobs/{id}/interests` counts currently-eligible workers per interest
  row in a bounded pass (interests per job are bounded by the daily quotas).
- Batching windows are recomputed from the event history at each activation
  (bounded to 10 minutes of events); the summary handler recomputes the window
  at execution time — replay-safe and deterministic (`uuid5` window identity).
