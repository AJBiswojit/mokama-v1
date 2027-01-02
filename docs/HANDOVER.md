# Session handover

> **Resume procedure (every session):** read `docs/PROMPT_19_IMPLEMENTATION_STATUS.md` (the persistent
> tracker), then this file, then `git status` and `git log` on `arena/0cd79aa4-mokama-v1`. The repository
> is the source of truth. Update the tracker at every substantive checkpoint.

## Current task — Prompt 19 Batch 19C-2 closure (authenticated TTS, notifications only)

- Tracker: `docs/PROMPT_19_IMPLEMENTATION_STATUS.md`, section "Batch 19C-2 closure record" (evidence, schema inventory, privilege reconciliation, the A to Z matrix, residuals). Owner decisions: `docs/DECISIONS.md` D-19-M, including the closure decisions A to E. No item is labelled awaiting owner confirmation.
- Built: `POST /api/v1/ai/tts` (notification identity only, server-resolved text, `en`, `hi`, `or`, `shubh`), a private per-recipient keyed-digest cache in private storage, the `ai_tts_audio` index (`0014`, then `0015` for generation-anchored retention), storage `delete_final`, and the hourly `TTS_CACHE_SWEEP` on the existing scheduler.
- Closure changes: a consent withdrawal committed between the cache read and the delivery re-check now releases that request's own quota charge (token-owned refund, no provider call, no reservation). Retention now starts at successful generation (`generated_at`, `expires_at = generated_at + 30 days`, set once at activation). The retention guard refuses any other write to those columns.
- Migration head: `0015_ai_tts_generation_anchor`. Application tables: 80 at head (0011: 72, 0012: 73, 0013: 79, 0014: 80, 0015: 80). ORM and physical table sets are identical.
- Known residuals: the platform default per-minute limiter sits in front of the AI quota. Odia copy has no native-review record in the repository (see the tracker). Job-summary TTS is a mandatory tracked follow-up and is not activated.
- Not done: job-summary TTS, production price provisioning (dev and test only), live provider calls, and the voice draft flow (19C-3).
- Verdict: see the tracker's closure record.

## Previous task — Prompt 19 Batch 19C-1 closure (authenticated STT)

- Tracker: `docs/PROMPT_19_IMPLEMENTATION_STATUS.md`, section "Batch 19C-1 closure record". Verdict and evidence are recorded there with exact node IDs.
- Branch `arena/0cd79aa4-mokama-v1`. Scope closed: D-19-J price review and staleness (approved), price lifecycle A to H, operator refusals for `scripts/provision_ai_price.py`, the `mokama_app` restricted-runtime evidence, and the authenticated ASGI stale-lease scenario.
- Defect fixed during closure: consent rows are now stamped with `clock_timestamp()` under the account lock, so the latest consent row is the last committed one (`app/modules/ai/consent.py`). Stale-lease defect fixed: a superseded STT owner cannot start a retry or release a newer lease (`app/modules/ai/speech.py`, `app/modules/ai/quota.py`).
- Gates, re-run in this session on `4d53822` after the sandbox reset: regression selection 673 passed, exit 0 (12 min 35 s); `make check VENV=/tmp/lockvenv` exit 0; `make docs-check` 9 of 9; migration upgrade, downgrade to 0011, re-upgrade and `alembic check` exit 0 on `mokama_migrations_test`. Earlier `/tmp` logs were lost in the reset and are not cited.
- Not done, and not a blocker for 19C-2: the deferred list in the tracker (19A and 19B residuals, `budget.reconcile_unknown` database-level guard, repository-wide `make ci-tests`, exact-head CI on py3.11 and py3.12, the final PR, live Sarvam certification).
- (At the 19C-1 closure) Verdict: 19C-1 STT ACCEPTED. Superseded: 19C-2 is now implemented, see the block above.
- (At the 19C-1 closure) Not started then: TTS (19C-2), now implemented; the voice draft flow (19C-3) is not started. WebM and M4A need a dependency proposal and approval before any work on them.
- Local tooling notes: load `eval "$(bash scripts/sandbox_services.sh env)"` before DB-backed tests. Run `make check` with `VENV=/tmp/lockvenv` for the locked environment. `mokama_migrations_test` must exist before `/tmp/m19_drill.py` runs.

## Current task — Prompt 19 (AI module and attendance closure, in progress)

- Tracker: `docs/PROMPT_19_IMPLEMENTATION_STATUS.md`. Last full gate: `a47f6bf` (1,737 tests, 86.12%, head `0013_ai_module`). No full gate has been run since; do not claim one.
- Latest checkpoint: Batch 19B offline provider layer `d088475`, with rolling TTS and AI feedback quotas `a9e060c` and the request-identity repair `74a61a0`. Full AI regression (unit and integration `test_ai_*` and `test_sarvam_*`): 327 passed, exit 0. Strict mypy clean (373 files, `/tmp/lockvenv`); ruff clean.
- Earlier: Batch 19A consent, quotas, privacy and optional evaluation retention (`f972926`); attendance and discrepancy work (`0ab664e` and before).
- Built this session: offline Saaras v4, Bulbul v3 and Sarvam-105B adapters with an injected transport, a bounded retry and failure policy, a Redis circuit breaker with a leased single probe, and admission (kill switches plus the exclusive cutoff `2027-01-01T00:00:00+05:30`). Not wired into any route or into `job_parse`.
- Not done (see the tracker table): Batch 19A closure items A to E (HTTP account isolation, restricted-runtime lifecycle, deletion through projections, independent downgrade drills, route matrix confirmation); the accounting items; Batch 19C voice routes; private TTS cache; the dispute-assistance route.
- Owner decisions recorded this session: rolling 60-minute window for TTS and AI feedback (D-19-E). Production consent notice copy is deferred to a separate content review; production AI consent stays unavailable until approved text exists.
- Open items: Sarvam `reasoning_effort` enum values, `usage` fields on the chat page, and the inner `json_schema` keys (`docs/ai/SARVAM_PROVIDER_CONTRACT.md`). Proposed product bounds are awaiting owner confirmation (D-19-F).
- Next: close Batch 19A items A to E with real evidence, then wire the async provider path into `job_parse` under the existing ordering tests.

## Current task — Prompt 18: Admin console APIs (final closure, PR #23)

Prompt 18 is delivered on branch `arena/ddc9146c-mokama-v1` (PR #23), based on
`main` at `ed8a656` (merged Prompt 17). Migrations `0010_admin_ops` +
`0011_safety_report_urgency` (0011 sole head, 72 tables, no new tables).
Decisions D-18-A..I in `docs/DECISIONS.md`; evidence trail in the Prompt 18
section of `docs/PROGRESS.md`. Final closure (D-18-I) landed the owner-restored
E-14 safety values (closed catalogue, server-derived persisted urgency,
10/account/Asia-Kolkata-day ordinary quota, urgent bypass with same-transaction
audit, reporter masking), the suspended-user notification allowlist projection
(24 positive types over restricted sessions; `Current` untouched), §14A
four-digit rate-limited suffix search with suffix-free audit and disabled access
logging, §14C super_admin-only start-processing data-request queue, block-driven
termination of PENDING requests through Prompt 12 machinery, the force-close
mandatory example confirmed end-to-end under the mock provider (earned +
guarantee RELEASE legs 10_000 + 10_000, refund 60_000 on the 80_000 principal),
and column-scoped runtime grants on risk_flags/reconciliation_items verified on
freshly rebuilt databases. Gate: 992 integration / 626 unit / 1,618 passed (all
1,602 prior outcomes preserved). Not done / next owners: Prompt 19 (AI) and
Prompt 20 (data lifecycle — owns data-request completion) are not started; no
live escrow is enabled; merging PR #23 is the owner's decision.

## Previous task — Prompt 17: Disputes and adjudication

Prompt 17 is delivered on branch `arena/3a7a3498-mokama-v1`, based on `main`
at `9f8b7c6` (merged Prompt 16, PR #21). Migration `0009_dispute_adjudication`
is the sole head (72 ORM-registered tables). The dispute engine is
`app/modules/disputes/` (service/router/handlers/schemas): financial raises
freeze uncommitted tranches and cancel `AUTO_APPROVE`; complaints (available
after authoritative settlement, 72 h window) never touch money. Decisions
adjudicate only the eligible remainder above the protected earned floor
(D-17-B), are intent-hash idempotent (D-17-C), carry explicit fault with
fault-only Honour (D-17-D), and go through maker-checker at/above the
manual-release threshold with party/linked-admin conflict of interest
enforced (D-17-E). ESCROW money moves only through dispute-authorized
reserves; RECORD_ONLY waivers move balance into `waived_paise` (D-17-F).
Timers alert but never decide on silence, and resolution restores the unit
and re-arms timers from the original anchors (D-17-G). Suspended accounts
keep a confined dispute surface; support sees masked presence only and is
denied evidence content (D-17-H). Settlement time is stamped only by
provider/counterparty confirmation (D-17-I). Evidence images are served only
as metadata-sanitized Pillow re-encodes (D-17-J/D-17-K); the Pillow
CVE-2026-137940 pip-audit ignore is a **temporary security exception
expiring 2027-01-27** (D-17-L) — enforced by a CI expiry guard, removable
only by upgrading to a patched Pillow or a renewed owner approval. Audit
results carrying it are reported as PASS WITH ONE APPROVED TEMPORARY
EXCEPTION, never vulnerability-free.

Not done / next owners: Prompt 18 (admin console APIs) builds on the queue,
assign and timeline surfaces; Prompt 19 may add the AI summary extension
point (deliberately left unimplemented here); Prompt 21 wires a real provider
behind the existing reserve/confirm seams — dispute execution already speaks
only in provider operations. The mock provider remains non-production only.

## Current task — Prompt 16: Hourly work execution (final policy alignment)

Prompt 16 is delivered on branch `arena/2572ab00-mokama-v1`, based on `main` at
`833dce1de5df2f92dc797e532ebb2924b54341a7` (merged PR #19, Prompt 15). It
supersedes PR **#20** (head `arena/568ec0a0-mokama-v1`, left open for the owner):
the two branches were built in parallel from the same base, so this branch cannot
be fast-forwarded onto #20 and #20 cannot be fast-forwarded onto this one. The
content reconciliation is recorded in the replacement PR description: every
public function and every test name that #20 adds exists here, all 19 differing
files are present on both sides, and the only textual "losses" are refactors
(migration grants are *stricter* here — column-level `UPDATE` instead of
table-wide) plus this branch's own newer documentation.

State: `0008_hourly_work_execution` is the sole head (71 ORM-registered tables).
The hourly machine is `app/modules/work/hourly.py` (pure policy) plus
`hourly_lifecycle.py` (durable transitions); it reuses the Prompt 15 session row,
the append-only `hourly_session_events` ledger, the Prompt 14 settlement verbs and
the Prompt 09 scheduler. `computed_amount_paise` is the immutable funding anchor;
O3A payable minutes, O7A approved base/additional minutes and the outstanding
overage stay separately identifiable; approval settles, and `PAID` comes only from
provider/counterparty confirmation. See `docs/WORK_EXECUTION.md` (hourly section),
`docs/DECISIONS.md` D-16-A..O, `docs/SCHEDULER.md` §16 and
`docs/SCHEMA_INVENTORY.md`.

Delivered in this final alignment:
D-16-A..N (audit corrections, executed HTTP/RECORD_ONLY/concurrency evidence,
contested-obligation and ledger conservation proofs, cancellation-then-approval
convergence, executed timer inventory) and **D-16-O**, the owner-approved hourly
employer-cancellation guarantee (12h window, frozen 25 %/50 % percentages, the
immutable base session value as reference, `max(earned, guarantee)` protection,
carve only from the base principal, never beyond captured capacity, never a
re-payment, worker cancellations unchanged, RECORD_ONLY obligations without ESCROW
operations). `tests/integration/test_work_hourly_cancellation_policy.py` is the
numeric §3 matrix and `tests/integration/test_work_hourly_handlers.py` the §4
focused handler/fence coverage.

Not done / next owners: Prompt 17 adjudicates contested attendance corrections,
claimed no-shows and unfunded overage obligations (preserved, never silently paid
or dropped). Production **wage-policy and regulatory review of the D-16-O
percentage guarantee** must complete before ESCROW runs live (recorded as an
external launch dependency in D-16-O and `docs/WORK_EXECUTION.md`). Real provider
execution is Prompt 21.

## Previous task — Prompt 15: Per-day work execution

Branch `arena/aae02a25-mokama-v1`, based on `main` at
`924b67bccd30f6524eca58721cee6f8fe97e915a` (merged PR #18, Prompt 14).
Implemented locally: the complete per-day work flow in new
`app/modules/work/` (state/repository/schemas/lifecycle/service/handlers/
router) reusing Prompt 12 work rows and Prompt 14 settlement seams.
Migration `0007_work_execution` is the sole head (no-show provenance,
due CHECKs, one-pending-proposal indexes, job site coordinates, and the
`work_finish_requests` mutual early-finish ledger; guarded downgrade;
69 ORM-registered tables).

Key semantics (see `docs/WORK_EXECUTION.md`, D-15-01..08): PAID only on
provider or both-side external confirmation; the no-show cutoff/reminder
resolve from the immutable booking snapshot through one shared calculation
also used by Honour, and an unresolved NO_SHOW blocks job completion;
wage reductions fail closed without an authoritative floor; bonuses are
capped distinct top-ups that never block base wage (funded-after-PAID
capture allowed for approved-day top-ups only); webhook settlement threads
the settings service. All 12 Prompt 15 timers are registered Mode A
handlers. Hourly execution (Prompt 16) and dispute resolution (Prompt 17,
DISPUTED days block but are not resolved here) remain untouched.

Evidence: `tests/unit/test_work_state.py` (9),
`tests/integration/test_work_daily.py` (19),
`tests/integration/test_work_api.py` (3) — all on real
PostgreSQL/Redis with the frozen clock, including the single-day
unresolved-no-show regression found during development.
Full suite (single pytest run with coverage): **1,270 passed, 0 failed, 0 skipped**, **85.48% coverage** (85% floor). `ruff check`/`ruff format --check` clean (272 files), strict `mypy` clean (272 source files), `scripts/check_docs.py` and docker-config validation pass, `pip-audit` clean (sandbox venv setuptools upgraded to 84.2.1; not a project dependency).

Final-acceptance gate on PR #19 (no merge performed): baseline re-derived
(1,240 collected at `924b67b` = 674 integration + 566 unit; Prompt 15 net
+30). Fixes: reopen relists remaining dates for a real replacement booking
(D-15-04), worker-reported receipts + capture-path settings (D-15-05),
rolling funding while `in_progress`, late external declarations for
cancelled assignments with approved worked days. Acceptance head:
integration 710 passed, unit 574 passed, full **1,284 passed / 0 failed /
0 skipped**, coverage **85.56%** (floor 85%; work/ 84.08%, payments/
78.17% combined). Owner-directed targeted corrections then closed the
three completeness gaps on the same branch (D-15-06..08): mutual early
finish inside `[end − 60m, end)` (worker request, employer accept/reject,
silence never completes, ordinary finish at/after the end supersedes;
support adjudication stays Prompt 17); no-show timing from the immutable
booking-policy snapshot (historical snapshots default to 4h/2h; live
settings never reinterpret accepted bookings); and a conservative internal
timer-reconciliation command for existing bookings (missing applicable
timers only, original snapshot deadlines, past-due/wrong/terminal →
review-required, `UNFUNDED` restrictions preserved, nothing fabricated).
Corrections evidence: +25 tests (1,309 total = 1,240 baseline −2 superseded
+71 cumulative; integration 723, unit 586, 0 failed/skipped), coverage
**85.67%** (work/ 85.12%, payments/ 78.30%). Remaining Prompt 16–17
dependencies: hourly execution/timers/proposals (16); DISPUTED adjudication
and support-review early finish (17). See the consolidated report on PR #19
for the full matrix.

Safety boundary unchanged: the mock provider is non-production only;
RECORD_ONLY records evidence, never provider settlement. Do not enable
live ESCROW or move real money. Next step after merge: Prompt 16 (hourly).

## Previous task — Prompt 14: ESCROW lifecycle (merged PR #18)

Prompt 14 merged into `main` at `924b67bc` (migration
`0006_escrow_lifecycle`). Its full evidence remains in the Prompt 14
section of `docs/PROGRESS.md` and the Prompt 14 CHANGELOG entry.

## Prompt 13 (historical) — Payment infrastructure and RECORD_ONLY declarations

Implemented on `arena/6813430c-mokama-v1`; PR #17 has since merged into
`main`. Migration `0005_payment_integrity` protects payment
identities/lifecycles and narrows runtime grants without adding tables.
Worker payment routes and signed webhook ingress are registered; external
payment declarations support partial confirmations, contests and durable
expiry; a contested RECORD_ONLY record blocks further declarations pending
authorized resolution. A concurrent declaration test exposed and fixed
stale ORM identity-map reads after `FOR UPDATE` in the counterparty
response path.

## Previous task — Prompt 12: Requests and booking (merged into this branch's base)

Branch `arena/d5bd41c9-mokama-v1`, based on merged main `0c4f783c` (after the
Prompt 11 PR). This is **Requests and Booking**: exactly five endpoints —
`POST /jobs/{id}/requests`, `POST /jobs/{id}/requests/{rid}/withdraw`,
`POST /requests/{id}/accept`, `POST /requests/{id}/reject`, `GET /me/requests` —
plus the real `REQUEST_EXPIRE` handler and the RECORD_ONLY booking commitment.
Binding rules are DECISIONS.md D-12-01..D-12-12.

Implemented: offered-terms provenance captured once at creation
(`offer_snapshot`/`payment_mode`/`offer_version`) and copied — never re-derived —
at acceptance, with the existing immutability trigger keeping it frozen; deadline
`min(sent_at + REQUEST_TTL_SECONDS, first_shift_start)` where `now == expires_at`
is already invalid; one durable solicitation per (job, worker) forever; single
outstanding request per listing; RECORD_ONLY acceptance atomically creating the
assignment, per-shift half-open reservations, `REQUEST_PENDING -> BOOKED`, the
cancelled expiry, answered statistics and a fast-accept Honour event (existing
authority, existing window); rejection measured but neutral; withdrawal/expiry
never counted as a worker response; job cancel atomically withdrawing a pending
request; blocking; contact disclosure only at `booked`/`in_progress`.

**Critical boundary held:** ESCROW acceptance fails closed with
`owner_prompt: "14"` and rolls the whole transaction back — no assignment, no
reservation, no job transition, no Honour, no outbox row. `BOOKING_EXPIRE` stays
unregistered and is documented as *unresolved*, explicitly not an alias of
`FUNDING_WINDOW_EXPIRE`.

Schema: migration `20261212_f1c8d3a65b92` (+3 columns, +4 CHECK constraints, +1
partial index; 67 application tables; single head; `alembic check` clean;
downgrade refuses once a request is accepted or carries an offer).

Evidence: `tests/unit/test_requests_contracts.py` (42) and
`tests/integration/test_requests_{service,api,scheduler}.py` (38/13/9) run on
real PostgreSQL with independent sessions, real ASGI clients and the real
scheduler claim→fence→complete path, including an accept-vs-reject race, an
accept-vs-expiry race, the GiST exclusion proof and atomic rollback on an
injected outbox failure. Delivery report carries the exact totals, CI run IDs and
the merge recommendation.

### Final merge gate (2026-12-12) — three defects corrected

The owner's 19-area gate found three genuine defects, all fixed within the
approved scope (D-12-13, D-12-14, D-12-15):

1. **Offered terms were complete, not immutable.** `mokama_app` holds
   column-level `UPDATE` on all fifteen `job_requests` columns, so the three
   provenance columns could be rewritten after the worker saw the offer. Added
   `guard_job_request_offer()` + `trg_job_request_offer_immutable`: every
   `DELETE` refused, one-time attach from all-`NULL` for genuine legacy rows,
   every later change to the three columns refused (alone, cleared, or together).
2. **A reopened listing could lose its timer forever.** `_rearm_job_expiry`
   hard-coded generation `2`; the second reopen cancelled the live `JOB_EXPIRE`
   and could not recreate it, leaving the listing `OPEN` and unexpirable. It now
   supersedes with `latest_generation() + 1`, refuses to arm a past deadline and
   closes the listing instead.
3. **A terminal request made its listing immortal.** `JOB_EXPIRE` counted any
   request row as a commitment, so after a rejection/withdrawal/expiry the
   handler no-opped forever. The probe is now `pending_request_exists`; a no-op
   that leaves a future-deadline listing unarmed re-arms it.

Gate-added suites: `test_requests_grants.py` (14),
`test_requests_reopen.py` (7), plus new cases in `test_requests_service.py`
(38, incl. lock-wait-synchronised concurrent acceptance and concurrent
answered-response fairness), `test_requests_scheduler.py` (9, incl. the real
`SchedulerEngine.tick()` path with a stale-fence rollback and a real
`OutboxPublisher` materialization), `test_requests_api.py` (13, incl. a
log/diagnostic confidentiality sweep) and `test_migrations.py` (+2, the Prompt 12
upgrade/downgrade round-trip with the downgrade's own refusal path).

Totals after the gate: **1137 passed, 0 skipped, 87.69%** coverage (floor 85);
integration 602, unit 535. Ruff clean, format 231 files, strict mypy **231 source
files** (the full CI scope: `app`, `scripts`, `tests`), `check_docs` 9/9, docker +
workflow validators PASS, both lockfile audits clean, `alembic check` clean at
single head `f1c8d3a65b92` / 67 tables.

**A CI failure worth remembering.** The first gate push passed `mypy app` locally
but CI failed in ~1 minute because the workflow runs **`python -m mypy`** over
`app`, `scripts` *and* `tests`. Widening the shared `claim_and_run` helper to
`dict[str, Any] | None` therefore broke `union-attr`/`index` checks in three
delivered Prompt 11 suites. Fixed by splitting it: `claim_and_run` keeps the
strict return and raises when nothing is claimable; `claim_and_run_optional`
carries the nullable variant. **Always run `make typecheck` / `python -m mypy`
bare, never `mypy app`, before pushing.**

Final state: PR #16 was merged at `e14a6c22ad5fbf51d9a22fbe586f4b33815d7d2f`;
this branch starts from the resulting mainline. Prompt 13 is the active task.
Do not merge its future PR without owner approval, and do not start Prompt 14.

## Previous task — Prompt 11: Discovery and Matching (PR, merged before this branch)

Exactly six endpoints plus the atomic `MATCH_BLAST` trigger inside
`POST /api/v1/jobs`; E12 ranking with the M6 fairness correction; three Mode A
handlers; append-only interest accounting with IST-day quotas and U-10 batching;
86400 s availability TTL; candidate privacy allowlist with bidirectional blocks;
bounded legacy reconciliation. Migration `20261211_e91f4d0a72c3`. Two genuine
defects found and fixed (D-11-13, D-11-14). Prompt 12 builds directly on its
worker chain, eligibility rules and scheduler patterns.

## Previous task — V3.1 security hotfix: `orjson` removed (MERGED, PR #13)

Branch `arena/ca6c93c5-mokama-v1`, based on merged main
`2937b1a5b246fe78d9f4b4172a7cc4ead3d7b5f9` (Prompt 10 PR #12 **MERGED** at
`2937b1a` from reviewed head `d9bc5c9`). This was a **narrow security hotfix**,
not Prompt 11 and not the Prompt 10 evidence-gap closure.

`pip-audit --strict` reported four advisories with no fix version against the
pinned `orjson 3.13.0`: PYSEC-2026-4403 (hash-colliding key cache in `loads()`),
PYSEC-2026-4404 (heap overflow in compact-list `dumps()`), PYSEC-2026-4405
(released-`memoryview` read in `loads()`) and PYSEC-2026-4406 (heap corruption in
nested-array `dumps()`). `3.13.0` is the newest PyPI release and every
3.10.6–3.13.0 build is affected, so no patched upgrade exists.

`orjson` was a direct, mandatory Prompt 00 bootstrap pin that the application
**never used** — no import anywhere, no `ORJSONResponse`, no
`default_response_class`/`json_serializer`; all serialization is already stdlib
`json`. It is removed from `pyproject.toml` and `scripts/build_lock.py`, and each
lockfile loses exactly one line with **no other version change**. Serialization
contracts (JSON response bytes, unicode, UUID/datetime, canonical idempotency
fingerprints, JWT, cursors, JSONB/Redis payloads, durable identities) are
preserved by construction and re-verified.

`scripts/build_lock.py --constrain` was added so a hotfix regeneration holds
every existing pin instead of drifting unrelated ranges; plain `make lock` would
have moved fastapi, boto3/bocore, idna and pyotp. See `docs/DECISIONS.md`
D-SEC-01 for the full evidence, exact diff and the residual
interpreter-bundled `setuptools` finding (not an application dependency).

Measured on this branch: **947 passed, 0 skipped** (484 unit, 463 integration),
**88.08%** coverage on real PostgreSQL 16 + Redis 6.2; strict mypy 202 files;
ruff, docs, Docker, workflow and lock checks green; `alembic check` clean at head
`b4d19c73ae62`, 66 application tables, no new migration; all three dependency
audits clean.

Do not switch branches, push to `main`, merge the PR, or start Prompt 11. The
next session continues at Prompt 11 (discovery/feed/matching) from a fresh branch.

## Current task — Prompt 10 job management (implementation complete)

Work is on assigned branch `arena/14e08770-mokama-v1`, based on merged main
`557224328d500cd138c3ca2f3c87ca7f74c61de8` (Prompt 09 PR #11 **MERGED** at
`318022e` reviewed). Prompt 10 migration `b4d19c73ae62` is the single Alembic
head after `a7c3f5e82b41` and adds no tables (66 unchanged): the global
`jobs_code_seq` allocator, `job_status_events.occurrence_key` (partial unique),
`jobs.last_activity_at`, `ix_jobs_employer_created`,
`ck_jobs_days_count_matches_span`, and `USAGE` on the sequence for `mokama_app`.

The jobs module lives in `app/modules/jobs/` (`router`, `service`, `state`,
`repository`, `schemas`, `masking`, `expiry`) and reuses the Prompt 01/02/05/07/09
machinery unchanged: UoW, HTTP idempotency, auth/eligibility, typed settings,
reference data, cursor pagination, transactional outbox, notification catalogue
and the durable scheduler. Read `docs/JOBS.md` for the full contract (routes,
validation matrix, the four state edges, edit/cancel refusal table, expiry
provenance and no-ops, masking, durable-identity boundary, database objects,
evidence and limitations).

Measured on this branch: **947 passed, 0 skipped** (484 unit, 463 integration),
**88.11%** coverage vs the 85% floor on real PostgreSQL 16 + Redis 6.2; strict
mypy, ruff, `alembic check` clean. Report job-module coverage separately, as
required (state 100%, router 96%, masking 96%, schemas 92%, service 91%,
repository 88%, expiry 77%).

Do not switch branches, push to `main`, merge the PR, or start Prompt 11.
Prompt 11 (discovery/feed/matching) owns everything job *discovery*; Prompt 12
owns requests/booking; Prompt 14 completes `cancel_with_settlement`; Prompt 18
owns the moderation endpoints that flip `is_hidden` (Prompt 10 already respects
the flag). No fee, penalty, refund or payment exists anywhere in Prompt 10.

## Prompt 09 — durable scheduler (historical; PR #11 MERGED)

Prompt 09 shipped from branch `arena/f011bcdc-mokama-v1` (based on merged main
`404e113`, Prompt 08 PR #10 **MERGED**) and is now **MERGED** to main at
`557224328d500cd138c3ca2f3c87ca7f74c61de8` via PR #11 (reviewed head `318022e`).
Its migration `a7c3f5e82b41` was the single Alembic head at merge: the Prompt 02
`scheduled_actions` table
extended in place with durable all-state `logical_key` identity plus the `otp_events(created_at)`
index, and the §24 outbox **column-level** UPDATE grant (defect reproduced and
fixed on scratch DB `mokama_outbox_repro`; evidence in `docs/SCHEDULER.md`).
The scheduler engine, six production handlers, SLA timer producers/cancel
hooks, heartbeat → `/readyz` required check, `scheduler_action_failed` admin
alert type and the §28 test matrix all land on this branch. Read
`docs/SCHEDULER.md` for the full contracts (identity, lock order, dispatcher,
retry, modes, handlers, heartbeat) and the honest limitations (no
admin-recipient notification delivery channel yet; manifest §28-vs-M8 name
reconciliation deferred to Prompts 11–14). Do not switch branches, push to
`main`, merge the PR, or start Prompt 10. `HONOUR_VERIFY` is now scheduled
(03:00 IST) via Prompt 08's `run_verification`; `HONOUR_APPEAL_OVERDUE` and
all other future workflow types are manifest-declared only and fail
observably if ever reached. All Prompt 02..08 capabilities are preserved.

## Prompt 08 — Honour Score, event history and appeals (historical; PR #10 MERGED)

Work was on assigned branch `arena/dc2347d7-mokama-v1`, based on merged main
`b9f206f` (Prompt 07 PR #9 merged at `7668005`). Prompt 08 migration
`e4a17c92d5b8` added no new tables (honour
provenance columns, composite FKs, reversal uniqueness, assignment-party
trigger). The merge gate completed: D-08-03 is RESOLVED and approved (worker
+5 with the worker counter; employer requested delta 0 with the employer
counter only; +3 `employer_on_time` separate) and recorded in
`docs/DECISIONS.md`. PR #10 is merged into `main`. Read `docs/HONOUR.md` for the event matrix, calculation,
durable identity, transaction/lock ownership, counters, appeals and
forward-compensation limits, admin proof, notifications, `HONOUR_VERIFY` and
producer responsibilities; `docs/PROGRESS.md` records local and GitHub
verification. The full chained suite passed 818 tests (365 integration,
453 unit), zero skips, 87.75% coverage against the 85% floor, including the
focused merge-gate evidence suite.

## Prompt 07 — notifications, delivery and outbox (historical; PR #9 MERGED)

Work was on assigned branch `arena/2ad00729-mokama-v1`, based on merged Prompt
06 commit `a716bc35b0acfc3c8dad8b8925300b8e1715c10e`. Prompt 06 is MERGED.
Prompt 07 migration `1bd7c0ba45f3` added no new
tables. Do not switch branches, push to `main`, or start Prompt 08/09. Read
`docs/NOTIFICATIONS.md` for endpoint inventory, worker dispatch, receipts,
retry semantics, privacy and production limitations; `docs/PROGRESS.md` records
local and GitHub verification. The local full chained suite passed 706 tests
(291 integration, 415 unit), zero skips, 86.69% overall and 71% notification
package coverage; merge is gated on exact-PR-head GitHub checks for Python
3.11/3.12, PostgreSQL 16 and Redis 7. No production external provider or
recovery finalization is enabled; synthetic adapter/receipt tests do not
represent provider integration. Do not merge the PR.

### What Prompt 03 delivers

- Migration `0005_reference_data_contract` (head; extends 0004). Translations are
  nullable with a review status; LGD and Census codes are namespaced; `is_active`
  and `sort_order` on the geography tables; the runtime role is read-only for
  reference data and settings. Downgrade refuses rather than discarding data.
- Settings: one typed registry (`app/modules/reference/settings_registry.py`),
  a service with a 60 s monotonic TTL, Redis invalidation on
  `mokama:settings:invalidate` (publish after commit only), and coalesced refresh.
- Seed: `make seed` (`scripts/seed_reference.py`). Idempotent. Operator values and
  reviewed translations survive reseeding.
- Geography importer: `make import-locations` (`scripts/import_locations.py`).
  Validates the full dataset first. Synthetic data is refused unless
  `--allow-synthetic`, and that flag is refused in prod. See `docs/DATA_IMPORT.md`.
- Six public endpoints under `/api/v1/ref`, with ETag, 304, `Vary` and a strict
  `/ref/config` allowlist.

### CI status

- First run on `1f19bce` (run 48103296077) failed 10 migration tests on py3.11 and
  py3.12. Confirmed defect: the fresh-database fixtures ran `CREATE DATABASE`, which
  needs CREATEDB. Reproduced locally under a non-CREATEDB role. The fix (`a8450ff`)
  resets the owned `mokama_migrations_test` in place. The historical CI cause is not
  confirmed: the CI service role was a superuser, and CI logs are not retrievable from
  the sandbox. See `docs/PROGRESS.md`, "Prompt 03 — evidence".
- Under the restricted role on the current tree: 35 passed, 1 failed. The failure is
  `test_runtime_database_role_is_real_restricted_and_non_owner`, which needs CREATEROLE
  (a Prompt 02 test). Known limitation.
- Final head: see the PR. CI on the exact head is the required gate.
- Redis 7 (the CI version) and Python 3.12 have not been run locally. Local runs use
  Redis 6.2.14 and Python 3.11.2.

### Known gaps

- Odia names are NULL on all 15 seeded trades and all 10 seeded employer categories.
  Hindi names are NULL on all 10 employer categories. Until these are supplied, a
  downgrade to 0004 is refused by design.
- `PROVIDER_MAX_HOLD_DAYS` must reject NULL before ESCROW is enabled. Not enforced
  yet. Prompts 13 and 14.
- `HOLD_BUFFER_DAYS` = 5 is flagged unverified.
- Two `PaymentMode` enums remain (D-03-15).

### Production geography is INCOMPLETE

No verified LGD export is in the repository, and the sandbox cannot download one
(the portal is CAPTCHA-gated; the sandbox allows only GitHub, npm and PyPI). No
district, block or code has been invented. The next session or operator must
supply a verified export and run `make import-locations` with a manifest. Until
then, any feature that needs real Odisha districts or blocks is blocked.

### Remaining gates and dependencies

The chained local gates passed on the code/docs head; verify the final
documentation commit in GitHub CI after push. Strict mypy, Ruff, docs, Docker syntax, lock check, workflow-equivalent
runtime dependency audit and Alembic drift passed locally. Do not activate production notices, scanned uploads or
identity recovery decisions without the approvals documented in
`docs/PROFILE_FILE_VERIFICATION.md`. Prompt 03 geography still requires a
verified LGD manifest and import; no synthetic location is launch data.

## Batch 19C-3 — voice-assisted job drafting (PARTIAL; checkpoint 3252dd8 pushed)

Read first: `docs/ai/VOICE_JOB_DRAFTING.md` (client contract and honest acceptance table),
`docs/DECISIONS.md` D-19-N to D-19-X, and `docs/ai/SARVAM_PROVIDER_CONTRACT.md` (job-parse v2).

Done: I3 extraction schema and strict parse; deterministic `build_draft`; authoritative reference
resolution; `source` extension on `/ai/job-parse`; VOICE_PROCESSING checks at every stage; IST
reference date per logical parse; wage ceiling read before spend; introductory-price boundary
tests at 2027-01-01T00:00:00+05:30.

Validated on the current tree: full suite 2,422 passed, 0 failed, 86.72% (floor 85%); `make check`
exit 0; `make docs-check` 9/9; `git diff --check` clean; fde1581 is an ancestor of the checkpoint.

Not done (blockers for `VOICE FLOW ACCEPTED`): the 16 E2E workflows through real ASGI routes;
the language dataset of at least 20 labelled scenarios; the restricted `mokama_app` runtime journey
for the voice path; an approved alias table for Hindi and Odia trade names; native Odia review;
current official post-introductory Sarvam pricing. Job-summary TTS remains deferred.

## Prompt 02 — schema, migrations and CI investigation (historical, MERGED)

## Batch 19C-3 — final checkpoint

- Verdict: `VOICE FLOW PARTIAL`. Not ready for 19D. External blockers: native Odia review, current
  official post-introductory pricing, approved alias table. 19D and Prompt 20 have not started.
- Branch `arena/0cd79aa4-mokama-v1`. Final tested tree is commit `2334e20` (see git log for any
  later docs-only commit). Migration head is unchanged: `0015_ai_tts_generation_anchor`.
- Evidence: full suite 2,521 passed, coverage 86.75%, `make check` exit 0, `make docs-check` 9/9.
- Tests to run first next time: `tests/integration/test_voice_e2e_workflows.py`,
  `tests/integration/test_voice_language_dataset.py`, `tests/integration/test_voice_restricted_runtime.py`.
- Date: the owner reports the intro price has expired. The sandbox clock reads 2027-01-02 UTC while
  the session date is 2026-12-29. This discrepancy is open for the owner. Pricing reads the injected
  clock and fails closed once the price is expired. No production price is activated.
