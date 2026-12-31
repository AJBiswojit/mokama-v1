# Prompt 19 — implementation status (persistent continuation reference)

Read this file, `docs/HANDOVER.md` and `git status` / `git log` at the start of every resumed session.
The repository is the source of truth; this file is updated at every substantive checkpoint.

## Branch and base

- Assigned branch: `arena/0cd79aa4-mokama-v1` (status `active`). Never create, switch, rename, force-push
  or merge. Never modify `main`. One eventual PR against `main`; no merge.
- Merged base: `7811319b588e34986480462e634f20cb82050b54` (`main`).

## Checkpoints

| Checkpoint | Meaning | Evidence |
|---|---|---|
| `a47f6bf` | Last **complete full gate** | Integration 1,065 + unit 672 = **1,737**; coverage **86.12%** (floor 85%); `GATE_EXIT=0`, `FINAL_EXIT=0`; migrations verified 0011→0012→0013 with downgrade and re-upgrade; **77** application tables; head `0013_ai_module`. Exact-head CI `52809664234` (py3.11 and py3.12 lint, types, tests, dependency audit, workflow syntax) success. |
| `2fbd53f` | Attendance: row 16 and row 18 evidence (`09d51a3`), approval-provenance trigger fix and binding test | Targeted: attendance regression 141 passed (exit 0); provenance test 2 passed; red-green confirmed. |
| `0b731fe` | Reconciliation bypass closed; verified non-billing release; feature-scope tests. Targeted: **183 passed**, exit 0 (AI, admin security, migrations, unit identity/pricing). Not full-gated. |
| `f972926` | Batch 19A consent, quota, privacy and optional evaluation retention (owner-acknowledged as substantial intermediate progress). Targeted: consent HTTP, job parse, quota, consent races, retention (9), privacy markers, migrations (54). Migration drill on `mokama_migrations_test`: exit 0. Strict mypy clean in `/tmp/lockvenv` (357 files). |
| `d088475` (Batch 19B; with `a9e060c`, `74a61a0`) | Rolling 60-minute TTS and AI feedback quotas (`a9e060c`); request-identity fixture repair (`74a61a0`); offline Sarvam HTTP adapters, resilience, Redis circuit breaker and admission (`d088475`). Full AI regression: **327 passed, exit 0** (unit and integration `test_ai_*` and `test_sarvam_*`). Strict mypy clean (373 files); ruff clean. Not full-gated. |
| `0ab664e` | **AI discrepancy resolution** (current head of this branch's AI work) | Targeted: 180 passed, exit 0 (discrepancy service 13, discrepancy HTTP 6, reconciliation, budget, concurrency, price versions, job parse, identity, admin security, migrations, unit identity/pricing). Migration drill on `mokama_migrations_test`: fresh head, single head, `alembic check` clean, guarded downgrade refusal with populated money, 0011→0012→0013 re-upgrade. Not full-gated. |

Earlier checkpoints: `c897222` (1,012 + 649 = 1,661; 85.97%; head `0012`; 73 tables); `7811319`/`1f8d39a` (998 + 626 = 1,624; 85.99%; head `0011`; 72 tables).

## Migration chain and inventory

- Linear chain: `… → 0011_safety_report_urgency → 0012_hourly_attendance_findings → 0013_ai_module` (head).
- Application tables at `a47f6bf`: **77**. Introspection also reports `alembic_version` (78 base tables in total).
- `0013` now also carries `ai_budget_counters.overrun_micro_inr` and `ai_reservations.authoritative_micro_inr` (additive, owner-approved as discrepancy accounting in the unmerged AI migration, `0ab664e`). The budget CHECK is unchanged.
- `0013_ai_module` creates `ai_price_versions`, `ai_budget_counters`, `ai_reservations`, `ai_attempts`, their immutability/overlap/CHECK guards, and runtime grants.

## Approved owner decisions and source references

- Attendance design (D-16-O amended, D-16-P, D-16-Q): `docs/DECISIONS.md`.
- Attendance read authorization `disputes.manage` only (D-19-A): `docs/DECISIONS.md` (commit `47925d9`).
- AI foundation (D-19): `docs/DECISIONS.md` (`42cdc3c`). Provider contract: `docs/ai/SARVAM_PROVIDER_CONTRACT.md` (`173c0af`).
- Sarvam-105B introductory price expiry `2027-01-01T00:00:00+05:30` as an **internal MoKama boundary** (not a Sarvam-supplied timezone); ₹10 input, ₹0.25 cached, ₹25 output per 1M tokens.
- Simulated test budget (not spend): monthly ₹2,000; STT ₹700; TTS ₹800; job parsing ₹300; dispute summaries ₹200. Actual authorized provider spend: **₹0**. `AI_ENABLED=false` by default.
- Reconciliation route design (D-19-B, this checkpoint): see `docs/DECISIONS.md`. The evidence-kind taxonomy is an implementation proposal and needs owner confirmation (see Owner decisions).

## Workstream status

Labels: `IMPLEMENTED_VERIFIED`, `IMPLEMENTED_PARTIAL`, `IMPLEMENTED_UNVERIFIED`, `NOT_STARTED`, `BLOCKED`, `DEFERRED_BY_OWNER`.

### Attendance (Part A)

| Item | Status | Implementation | Executed evidence |
|---|---|---|---|
| Authenticated HTTP propose, approve, reject, reads | IMPLEMENTED_VERIFIED | `app/modules/work/attendance_router.py` (`f44f241`, `2f8602b`) | `tests/integration/test_work_attendance_http.py` (ASGI, real tokens, recent TOTP, maker≠checker, COI); passed at `366caec` targeted run |
| Read-level authorization (support excluded) | IMPLEMENTED_VERIFIED | `attendance_router.py` `ReadPrincipal` = `disputes.manage` | `tests/integration/test_attendance_read_projections.py` (4 tests, `513b236`) |
| Dispute binding refusal (`dispute_not_for_session`) | IMPLEMENTED_VERIFIED | `app/modules/work/attendance.py` (`propose_finding`) | `tests/integration/test_work_attendance_dispute_binding.py` (2 tests, `3a69bdc`); mapping row 17 PASS |
| Revoke between authorization and transaction | IMPLEMENTED_VERIFIED | `_mutate` in-transaction `authorize(..., recent=True)` | `test_session_revoked_between_authorization_and_transaction_writes_nothing` (`test_work_attendance_http.py`) |
| Stale TOTP at HTTP boundary | IMPLEMENTED_VERIFIED | `authorized(DISPUTES, recent=True)` | `test_work_attendance_http.py` (boundary tests) |
| Attendance execution atomic with approval, zero findings on failure | IMPLEMENTED_UNVERIFIED | `attendance.py` | Existing gap-closure suites; not re-audited in this session |
| ESCROW provider-confirmation scenarios A/B/C (40 000 / 10 000 guarantee / 50%) | IMPLEMENTED_VERIFIED | `attendance.py`, `payments/cancellation.py` | `tests/integration/test_work_attendance_escrow_evidence.py` (prior full gate) |
| RECORD_ONLY conservation (`agreed = confirmed + balance + waived`) | IMPLEMENTED_VERIFIED | `attendance.py` | `tests/integration/test_work_attendance_record_only_conservation.py` (prior full gate) |
| Approval provenance trigger | IMPLEMENTED_UNVERIFIED | `0012` `guard_attendance_finding_provenance` | Trigger exists; a dedicated provenance-binding test is not yet confirmed |
| Restricted `mokama_app` lifecycle for propose and decide (mapping row 16) | NOT_STARTED | — | Only denied UPDATE/DELETE/INSERT are executed (`test_work_attendance_gap_closure.py`) |
| Populated 0012 downgrade refusal (mapping row 18) | NOT_STARTED | `0012` downgrade guard | Fresh 0011→0012→0013 and guarded round-trip executed at `a47f6bf`; populated refusal not executed |

Mapping: `docs/ATTENDANCE_EVIDENCE_MAPPING.md`. Row 17 is now PASS. Rows 16 and 18 remain PARTIAL until the two NOT_STARTED items are executed.

### Phone masking (section 4)

| Item | Status | Implementation | Executed evidence |
|---|---|---|---|
| Unprefixed and Indian-format mobile masking in free text | IMPLEMENTED_VERIFIED | `app/core/redaction.py` (`c48887e`) | `tests/unit/test_phone_masking_regression.py`, `test_redaction.py`, `test_log_masking.py` (64 passed at `366caec`) |
| Structured money never masked | IMPLEMENTED_VERIFIED | Masker only rewrites strings in the logging processor and DB/Redis diagnostics | Regression `test_integer_money_fields_are_never_masked_by_the_log_redactor` (`366caec`) |
| Known trade-off | — | A bare 10-digit number starting 6–9 in free text is masked, even if it is a paise value (₹6–10 crore). Recorded in `DECISIONS.md` (D-19-A). | — |

### AI accounting (section 5)

| Item | Status | Implementation | Executed evidence |
|---|---|---|---|
| Migration `0013_ai_module` and ORM parity | IMPLEMENTED_VERIFIED | `app/db/migrations/versions/0013_ai_module.py`, `app/db/models/ai.py` | `alembic check` clean; migration sequence verified at `a47f6bf` |
| Price versions, expiry boundary, immutability | IMPLEMENTED_VERIFIED | `app/modules/ai/pricing.py`, `repository.py` | `test_ai_price_versions.py` (5), `test_ai_pricing.py` (46 unit) |
| Database-authoritative budget admission (global and feature caps) | IMPLEMENTED_VERIFIED | `app/modules/ai/budget.py` (`reserve`), counters with CHECK | `test_ai_budget.py` (13 incl. intent test) |
| Same-key replay with conflicting intent | IMPLEMENTED_VERIFIED | Fixed in `7b130c6`: replay recomputes the bound under the stored price version | `test_same_key_conflicting_bound_is_refused_not_silently_replayed` (failed before fix, passes after) |
| Concurrent identical requests reserve once | IMPLEMENTED_VERIFIED | row locks via `lock_counters` | `tests/integration/test_ai_accounting_concurrency.py` (`6eb35d0`) |
| Concurrent distinct requests cannot overspend a cap | IMPLEMENTED_VERIFIED | row locks | same file (8 concurrent, cap for 2) |
| Concurrent reconciliation decides an UNKNOWN reservation once | IMPLEMENTED_VERIFIED | `reconcile_unknown` locks reservation | same file |
| Discrepancy resolution: four outcomes, two-person approval, reauthorization, idempotency, mandatory audit | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/discrepancy.py`, routes in `app/modules/ai/router.py` (`0ab664e`) | `tests/integration/test_ai_discrepancy_resolution.py` (13 passed), `test_ai_discrepancy_http.py` (6 passed) |
| Mandatory example: budget 2,000, committed 1,990, reservation 10, actual 15 | IMPLEMENTED_VERIFIED (targeted) | `budget` overrun accounting | Actual 2,005, overrun 5, zero capacity, admission refused, duplicate confirmation inert (service and HTTP) |
| Smaller overrun within the monthly budget; no release of unrelated UNKNOWN | IMPLEMENTED_VERIFIED (targeted) | `_settle` touches only its own reservation | `test_resolution_releases_only_its_own_reservation`; conservation test |
| Audit persistence failure rolls back the whole resolution | IMPLEMENTED_VERIFIED (targeted) | single unit of work | `test_audit_persistence_failure_rolls_back_the_whole_resolution` |
| Revocation between authorization and mutation writes nothing | IMPLEMENTED_VERIFIED (targeted) | in-transaction reauthorization | `test_revoked_between_authorization_and_transaction_writes_nothing` (HTTP) |
| Concurrent price-version activation | NOT_STARTED | — | DB overlap trigger exists, race not tested |
| Recovery racing provider submission | IMPLEMENTED_PARTIAL | `expire_inflight_attempt`, `record_unknown` | Sequential tests only (`test_ai_budget.py`) |
| UNKNOWN as subset of reserved; never auto-released | IMPLEMENTED_VERIFIED | `_mark_unknown`, CHECK `unknown ≤ reserved` | `test_unknown_outcome_retains_reservation_and_is_never_auto_released` |
| Usage above reservation becomes UNKNOWN, never clamped | IMPLEMENTED_VERIFIED | `record_success` | `test_usage_above_reservation_is_unknown_not_silently_absorbed` |
| Month rollover (IST) | IMPLEMENTED_VERIFIED | `ist_month_key` | `test_ist_period_boundary_selects_the_correct_counter` |
| Owner-approved reconciliation safeguards (evidence ref opaque, discrepancy never clamped, inert replay, open-discrepancy admission block) | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/reconciliation.py` (`f8f723a`), `repository.open_discrepancy_count`, `budget.reserve` | `tests/integration/test_ai_reconciliation_safeguards.py` (6 passed) |
| Request identity: scoped key, intent fingerprint, replay and conflict (§3) | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/identity.py`, `job_parse.py`, migration `0013` `intent_fingerprint` (`f8f723a`) | `tests/integration/test_ai_request_identity.py` (5 passed), `tests/unit/test_ai_identity.py` (4 passed), `test_ai_budget.py`, `test_ai_job_parse.py` |
| Reconciliation route | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/reconciliation.py`, `app/modules/ai/router.py` (`9045cf0`); permission `ai.reconcile` in `app/modules/admin_auth/permissions.py` (super_admin only) | `tests/integration/test_ai_reconciliation_http.py` (11 ASGI tests: super_admin commit and release, replay, key conflict, evidence-kind mismatch, missing amount, role refusal, stale and missing TOTP, revocation race, AI-disabled). Route matrix updated in `test_admin_security.py` (`ai-accounting` section). |
| Restricted-role grants for accounting operations (5C) | IMPLEMENTED_UNVERIFIED | grants in `0013` | No restricted `mokama_app` lifecycle test for the AI tables yet |
| `AI_UNAVAILABLE` error code and HTTP 503 | IMPLEMENTED_VERIFIED | `AIUnavailableError` in `budget.py` | Used by fail-closed tests |
| `AI_UNAVAILABLE` localized text (en, hi, or) | IMPLEMENTED_VERIFIED (owner-approved copy) | `app/core/messages/{en,hi,or}.json`, `AIUnavailableError` default message, empty envelope details (`3541c61`) | `test_disabled_ai_returns_localized_unavailable_for_every_locale` (`test_ai_job_parse_http.py`); `tests/unit/test_i18n.py` 27 passed. Copy is owner-approved interface copy, not native evaluation or verified translation (D-19-D). |
| Global and feature kill switches | IMPLEMENTED_VERIFIED | `app/modules/ai/gate.py`, `app/core/config.py` (`AI_ENABLED=false`) | `test_ai_gate_privacy.py` (unit), `test_ai_job_parse.py::test_disabled_feature_never_reaches_the_provider` |
| Reconciliation not blocked by kill switches | IMPLEMENTED_VERIFIED | route calls no provider | `test_unknown_reservation_reconciles_with_ai_disabled` |
| Pre-model sanitiser | IMPLEMENTED_VERIFIED | `app/modules/ai/privacy.py` | `test_ai_gate_privacy.py`, `test_phone_number_is_masked_before_the_model_sees_it` |
| Strict typed output parser (no repair) | IMPLEMENTED_VERIFIED | `app/modules/ai/outputs.py` | `test_invalid_model_output_is_rejected_not_repaired_and_still_charged` |
| Fake-provider job-parse draft (no job created) | IMPLEMENTED_VERIFIED | `app/modules/ai/job_parse.py`, `providers.py` | `test_ai_job_parse.py` (10) |
| Authenticated job-parse route `POST /api/v1/ai/job-parse` (employer only, no job created, `Cache-Control: no-store`) | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/feature_router.py` (`050fd81`) | `tests/integration/test_ai_job_parse_http.py` (8 passed, authenticated ASGI) |

### Batch 19A closure and Batch 19B (this session)

Labels follow the same vocabulary. Rows marked NOT_STARTED are not implemented and not evidenced.

| Item | Status | Implementation | Executed evidence |
|---|---|---|---|
| Rolling 60-minute quota for TTS and AI feedback (owner decision) | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/quota.py` (`TTS_HOURLY`, `AI_FEEDBACK_HOURLY`, rolling sorted-set scripts) | `tests/integration/test_ai_rolling_quota.py` (13 passed, real Redis): 60 permitted, 61st refused, midnight no reset, exact capacity return at 3,600 s, burst frees together, `Retry-After`, 80 concurrent admit 60, replay no-op, scoped and stale refunds, account isolation, Redis-down fail-closed |
| Daily IST quotas unchanged | IMPLEMENTED_VERIFIED (targeted) | `quota.py` `ist_day` | `tests/integration/test_ai_quota.py` (14 passed); superseded fixed-hour assertion replaced by a refusal test |
| Saaras v4 STT adapter (offline) | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/sarvam/stt.py`, `contract.py` | `tests/unit/test_sarvam_adapters.py` (37 collected, part of 72 with the LLM file): multipart fields, `en-IN`/`hi-IN`/`od-IN` mapping, strict WAV validation, malformed responses UNKNOWN |
| Bulbul v3 TTS adapter (offline) | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/sarvam/tts.py` | `test_sarvam_adapters.py`: exact request, caching disabled, approved speaker only, 2,500-character limit, strict base64 and WAV header, decoded size bound |
| Sarvam-105B adapter (offline), both request shapes | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/sarvam/llm.py` | `tests/unit/test_sarvam_llm.py` (35 collected): job-parse and dispute-summary shapes, user-only content, sanitised input, usage normalisation, truncated and empty output refused, hostile drafts rejected (extra keys, dates, string money, bounds) |
| Transport resilience matrix | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/sarvam/transport.py`, `failures.py` | `tests/unit/test_sarvam_transport.py` (30 collected): DNS/connect, connect and pool timeouts (NOT_SENT), write, read and lost response (UNKNOWN, no retry), 401/402/403/429/5xx/400/422, Retry-After, oversized, deadline, durable attempt hook order, cancellation propagation, key never in diagnostics |
| Redis circuit breaker with leased single probe | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/circuit.py` | `tests/integration/test_ai_circuit_breaker.py` (12 collected): closed, open, cooldown, 20 concurrent requests admit one probe, success closes, failure reopens, stale probe ignored, Redis-down fail-closed |
| Admission (kill switches and exclusive price cutoff) | IMPLEMENTED_VERIFIED (targeted) | `app/modules/ai/sarvam/admission.py` | `tests/unit/test_sarvam_admission.py` (7 collected): cutoff `2027-01-01T00:00:00+05:30` refused at the instant, admitted one microsecond earlier; kill switches refuse |
| Request identity under consent and quota gates (regression repair) | IMPLEMENTED_VERIFIED (targeted) | `tests/integration/test_ai_request_identity.py` | 5 passed. Defect: these tests were not rerun after the consent batch and failed closed correctly; fixed by granting real consent to real accounts and passing the quota store. Assertions unchanged. |
| Provider wiring into `job_parse` (async adapters into the sync `LLMProvider` path) | NOT_STARTED | — | `job_parse` still uses the synchronous fake protocol. Wiring needs an async provider path and a separate ordering review. |
| Circuit breaker and admission wired into the live call path | NOT_STARTED | — | Components exist and are tested; no caller invokes them yet |
| Batch 19A closure A: account isolation over HTTP (multi-session, role switch, token refresh, shared IP, cross-account reservation and consent reuse) | NOT_STARTED | — | Only quota-key isolation is covered (`test_accounts_are_isolated_and_the_key_ignores_sessions_and_roles`) |
| Batch 19A closure B: restricted `mokama_app` runtime for consent, evaluation records, one-way deletion, DELETE and restoration refusal | NOT_STARTED | — | Grant inventory test covers privilege catalog only |
| Batch 19A closure C: deletion reaches projections, exports, related records and logs | NOT_STARTED | — | Expiry and idempotent deletion are covered by `test_ai_retention.py` (9 passed); projections and exports are not |
| Batch 19A closure D: independent scratch downgrade refusals per fact type | NOT_STARTED | — | Only populated-money refusal in the drill |
| Batch 19A closure E: route matrix for discrepancy and legacy reconcile; AI-disabled approved reconciliation | NOT_STARTED in this session | — | Prior coverage: `test_admin_security.py` `ai-accounting` section and `test_ai_reconciliation_http.py` AI-disabled case |
| Accounting: restricted lifecycle, price activation race, recovery versus submission, reconciliation versus admission, replay after idempotency expiry, `reconcile_unknown` architecture guard | NOT_STARTED | — | Earlier sequential tests only |
| Batch 19C voice routes, private TTS cache, dispute-assistance route | NOT_STARTED | — | — |

### Not started (privacy, providers, features)

NOT_STARTED: audio validation at the route boundary and deletion; authenticated voice routes (STT, TTS); dispute assistance; duplicate detection; feedback and evaluation routes; admin usage and cost reporting (Prompt 18 `GET /admin/ai/usage` exists, but Prompt 19 cost reporting does not); the 40-case acceptance inventory; final documentation. Consent, redaction and optional evaluation retention are implemented (Batch 19A, see above). Adapter code for STT, TTS and the LLM exists offline but is not yet wired to any route.

## Existing implementation vs evidence

- **Existing implementation** — in the repository, including commits made before this session.
- **Executed targeted evidence** — tests run and passing at the stated commit (not a full gate).
- **Complete full-gate evidence** — `make ci-tests` plus docs, Docker, workflow, lockfiles, audits and migrations on one committed tree. Only `a47f6bf` qualifies.
- **Exact-head GitHub CI evidence** — only `52809664234` on `a47f6bf`.
- **Live-provider certification** — none. No live inference, no live ESCROW, provider spend ₹0.

## Reconciliation bypass closure (`20253a2`)

- The original `POST /admin/ai-accounting/reservations/{id}/reconcile` and `reconciliation.reconcile` committed or released exposure on one super_admin's authority and an opaque reference. The economic branches now refuse with `two_person_approval_required` before any write. Malformed amounts still return 422 first. The discrepancy report branch (evidence intake, no balance change) is kept.
- Superseded tests (each rewritten as a refusal test with zero side effects, not deleted): `test_ai_reconciliation_http.py` (commit, same-key replay, release, AI-disabled), `test_ai_reconciliation_safeguards.py` (identical replay, audit provenance, release once).
- `budget.reconcile_unknown` has no HTTP or service caller. It remains an internal primitive, used by the approved release path and by its own tests.
- Verified non-billing release (`0b731fe`): `VERIFIED_NOT_BILLED` releases only its own reservation with `PROVEN_NOT_BILLED` evidence and no amount. It is refused only when a billed amount is already recorded.

## Budget scopes (item D)

- Approved scopes: **global** and **feature** (`FEATURE_BUDGET_MICRO_INR`, for example `job_parse` ₹300). No account-specific AI budget exists in the schema or the approved design. This is a **policy gap**, not a test gap. Do not invent an account budget. Account isolation is enforced through reservation ownership (still to be tested under concurrency).
- Tests: 1,900 prior + 10 reservation + 15 actual gives 1,915 committed, 85 remaining, zero global overrun, and the 5 INR recorded as a reservation underestimate. A feature-budget overrun is separate from the global budget.

## Targeted evidence since `a47f6bf` (this session)

- Commits: `3541c61` (AI_UNAVAILABLE localized copy and empty details), `f8f723a` (request identity and reconciliation safeguards), `050fd81` (job-parse HTTP route), `0543ef4` (DECISIONS D-19-B and D-19-D).
- Broader targeted regression at the state of `f8f723a` plus the route: `tests/integration/test_ai_*.py`, attendance HTTP, dispute binding, read projections, admin security, migration pin, i18n, phone masking, AI gate/pricing/identity unit tests, redaction and log masking: **295 passed, exit 0**. This is targeted evidence, not a full gate.

- `tests/integration/test_attendance_read_projections.py`: 4 passed.
- `tests/integration/test_work_attendance_dispute_binding.py`: 2 passed.
- `tests/integration/test_ai_accounting_concurrency.py` and `test_ai_budget.py`: 16 passed (before the route was added).
- `tests/integration/test_ai_reconciliation_http.py`: 11 passed.
- `tests/integration/test_admin_security.py::test_every_protected_route_checks_current_permission`: passed after the `ai-accounting` matrix update.
- Broader run (admin security, permissions, AI suites, attendance HTTP): 129 passed, 1 failure (the route-matrix case above), fixed and re-run.
- `tests/unit/test_phone_masking_regression.py`, `test_redaction.py`, `test_log_masking.py`: 64 passed.
- `ruff check app tests`, `ruff format --check`: clean. `mypy` clean on the touched AI modules (the 12 errors reported by `mypy app/main.py` are in `app/modules/payments/funding.py` and pre-exist at HEAD).

## Remaining acceptance gaps

1. Attendance: no PARTIAL rows remain in `docs/ATTENDANCE_EVIDENCE_MAPPING.md` (Part 1 33 PASS, Part 2 18 PASS). Rows 16, 17 and 18 were reconciled with executed evidence.
2. AI: concurrent price-version activation (must not overlap); recovery racing provider submission beyond sequential tests; concurrent reconciliation versus overrun admission; stale-approval invalidation under concurrency; reconciliation replay after HTTP idempotency expiry; cross-account reservation and draft isolation; restricted `mokama_app` lifecycle for the AI tables.
4. Restricted-role grant evidence for AI accounting tables (5C).
5. `AI_UNAVAILABLE` localized text (blocked, see Owner decisions).
6. All NOT_STARTED workstreams in the section above.
7. Full gate on the final tree; exact-head CI on py3.11 and py3.12 for the final head.

## Genuine unresolved owner decisions

None open for the Prompt 19 items already worked. Resolved: `ai.unavailable` copy (approved verbatim for en, hi, or, D-19-D); reconciliation evidence kinds (approved with safeguards, D-19-B and D-19-D).

Resolved in this checkpoint: the resolution path for an open discrepancy, authorized by the owner and recorded as DECISIONS item 8 (`0ab664e`).

Owner decision (this checkpoint): **no new discretionary waiver mechanism** under Prompt 19.
- Worker obligations: Prompt 17 adjudication remains authoritative. Protected earned wages cannot be waived indirectly. Valid existing waivers are preserved. Unresolved disputes preserve applicable entitlements. No attendance finding waives wages automatically. No AI system may authorize a waiver.
- AI expenditure: UNKNOWN stays reserved. UNRESOLVED stays financially unresolved. Acknowledgement cannot release capacity. Verified billing evidence permits reconciliation. Verified non-billing evidence permits release. Corrected charges need attributable adjustments. No write-off or financial waiver.
- AI expenditure accounting is independent of ESCROW, RECORD_ONLY and worker wage accounting.
- Contract and reachability of the earlier "waiver" gap: the Prompt 17 RECORD_ONLY waiver path (`agreed - max(earned, guarantee)`) is structurally unreachable through services (see `docs/ATTENDANCE_EVIDENCE_MAPPING.md` Part 3). Under this decision it stays unreachable and is not a Prompt 19 blocker.

## Batch 19B: asynchronous job-parse integration (2026-12-29)

Owner decision D-19-H approves Sarvam V2 (`POST /v2/chat/completions`, `sarvam-105b`). The
job-parse provider boundary is now asynchronous. The fake and the production Sarvam adapter implement
the same `LLMProvider` protocol. The route uses the connected provider through `app.state.llm_provider`.

Evidence layers, kept separate:

| Layer | Tests | Result |
| --- | --- | --- |
| Standalone adapter, mocked `httpx.MockTransport` (`tests/unit/test_sarvam_provider.py`) | 18 | passed |
| Service integration, real PostgreSQL and Redis, mocked Sarvam transport (`tests/integration/test_ai_job_parse_sarvam.py`) | 13 | passed |
| Authenticated ASGI HTTP, real PostgreSQL and Redis, mocked Sarvam transport (`tests/integration/test_ai_job_parse_sarvam_http.py`) | 9 | passed |
| Full AI and Sarvam regression (`tests/unit/test_ai_*.py`, `tests/unit/test_sarvam_*.py`, `tests/integration/test_ai_*.py`) | 371 | passed, exit 0, 290.7 s |
| Live provider verification | none | **deferred**. No credentials, no network, ₹0 spend |

Service cases (`test_ai_job_parse_sarvam.py`): A success through V2 with exact usage; B proven-unsent failure
then success, billed once; C exhausted proven-unsent failures release the remaining reservation; D read
timeout and E lost response stay UNKNOWN and are not repeated; F invalid output keeps the charge and refuses
the draft; G missing usage is UNKNOWN, not free; H accounting write failure after submission is UNKNOWN; I
cancellation during submission is UNKNOWN and propagates; J consent withdrawn between attempts stops the
retry; K price expiry (exclusive cutoff) between attempts stops the retry; L breaker opened by another
instance stops the retry; identical replay submits once; conflicting intent with the same key is refused.

HTTP cases (`test_ai_job_parse_sarvam_http.py`): employer receives an editable draft through V2 with
`no-store`; worker and anonymous callers never reach the provider; missing consent and withdrawn consent
produce no submission; disabled AI produces no submission; identical replay produces one submission;
hostile output is refused and creates no job; contact details are absent from the wire; a read timeout
keeps the reservation UNKNOWN.

Retry accounting (verified against existing code, not redesigned): `begin_attempt` keeps its `reserved`
guard. A proven-unsent failure returns the reservation to `reserved` while attempts remain, and a final one
releases the remainder. `release_unauthorised` was extended to release a reservation whose attempts are all
`failed_before_send`. Any in-flight, succeeded or UNKNOWN attempt still blocks release.

Circuit breaker: admission runs after the monetary reservation and before the durable attempt. A refusal
releases the reservation and abandons any probe lease (`CircuitBreaker.abandon`). Each attempt records its
outcome once. A success is recorded before settlement, so a local write failure is not counted as a
provider failure.

Provider call placement: the provider call happens outside every transaction. This is true by code order.
It is not instrumented by a test in this batch.

Not executed in this batch: the full `make check`, `make ci-tests`, exact-head CI, and the migration drill.
Also not re-run as HTTP cases: quota exhaustion and budget exhaustion (both still covered at service level by
the existing suites); concurrency races; cross-account draft access (drafts are not persisted).

Not started in this batch: authenticated speech-to-text (Saaras v4), text-to-speech (Bulbul v3, `shubh`), the
voice-assisted draft flow, the WebM and M4A dependency proposal, and the Batch 19A closure items A–F.

## Next implementation task

The Prompt 19 scope is not complete. Remaining work in priority order, none yet done in this session:

1. Restricted-role AI accounting lifecycle as `mokama_app` (5C), with protected history mutation denials. **Not started in this checkpoint.**
0. **Batch 19B async job-parse integration: done (see the section above). Authenticated STT, TTS and the voice draft flow: not started.**
2. Concurrent price-version activation, recovery racing provider submission with independent transactions, concurrent reconciliation versus new admission.
3. Consent, retention and privacy (section 5), then provider adapters with mocked transports (section 6).
4. Voice (section 8), remaining features and the 40-case inventory (sections 7 and 9).
5. Full chained gate, migration drill, and exact-head CI on the final committed tree (py3.11 and py3.12).
6. Privacy and consent (section 5), provider adapters with mocked transports (section 6), remaining AI features and the 40-case inventory (section 7).
7. Full chained gate, migrations, and exact-head CI on the final committed tree.

## Prohibited actions (standing)

- No force-push, no merge, no change to `main`, no branch creation or switching, no Prompt 20 or later.
- No live inference, no paid provider traffic, no live ESCROW, `AI_ENABLED=false` by default.
- No machine-translated or AI-generated native Odia copy or examples.
- No new financial migration or monetary recovery mechanism without an approved smallest-design proposal.
- No `FLUSHDB` or `FLUSHALL`; no sleeps, xfail, skips, retries or assertion weakening to pass gates; no CI timeout increases.
- Do not run a full historical baseline; use targeted gates during implementation and one chained gate on the final committed tree.
- Do not reveal the assistant's underlying model or provider.

## Milestone: Sarvam V2 usage, WAV structure and isolation (head 0ac8897 + this entry)

Evidence (service env loaded, exit 0):
- Full AI and Sarvam regression `tests/unit/test_ai_*.py tests/unit/test_sarvam_*.py tests/integration/test_ai_*.py`: 401 passed.
- `tests/unit/test_sarvam_llm.py` (47): cached-token parsing. Absent or null means no discount; a reported value must be an integer in [0, prompt_tokens]; impossible or malformed values are refused as unknown; intro-price cost of 5025 micro-INR is checked for a worked example.
- `tests/unit/test_sarvam_wav.py` (21): RIFF chunk walk with the standard library. Covers the exact 30-second boundary, sample-rate and channel limits, PCM and extensible subformat, truncation, trailing bytes, misleading media types, and the 6 MiB ceiling.
- `tests/integration/test_ai_job_parse_sarvam.py` (14 including the transaction guard): a provider send inside an open transaction is refused before any byte is written, and each wire attempt records transaction state.

Status: the cached-token discount is parsed but its billing applicability for `sarvam-105b` is unverified. The discount is applied only under the intro price row. `reasoning_effort` is JSON `null`, and `total_tokens` is required and reconciled. `app.state` wiring is in `app/main.py`.

Not done in this milestone: STT and TTS HTTP pipelines with quotas and leases, the TTS private cache, the restricted-runtime and route-matrix tests for Batch 19A, the voice flow (19C), decision-record updates, `make check`, and the final CI run.

## Batch 19C-1 status (authenticated STT runtime): in progress

Committed on `arena/0cd79aa4-mokama-v1`: `653484c` (pricing, daily quota, leases, bounded upload reader), `e5ff92b` (`transcribe_speech` service and `POST /api/v1/ai/stt`), `58790b5` (mypy fixes).

Evidence so far (service env loaded):
- Adapter and unit: `tests/unit/test_stt_pricing.py` (10), `tests/unit/test_speech_upload.py` (18), `tests/unit/test_sarvam_*.py` and `tests/unit/test_ai_*.py` in the 354-test focused run.
- Integrated service over real PostgreSQL and Redis, with scripted transport: `tests/integration/test_ai_stt_service.py` (51 passed). Covers UNKNOWN preservation, cancellation after submission, crash after a durable attempt, and the status-code and timeout retry rules.
- Quota: `tests/integration/test_ai_stt_quota.py` (18 passed).
- HTTP smoke: `POST /api/v1/ai/stt` is registered and returns 401 before the body is read when unauthenticated.
- `make check` exits 0 (ruff, format, mypy over 385 files).

Not yet done for 19C-1: the STT price version is still a Python function, not a DB row (missing or expired prices fail closed); ASGI tests for authorized success and the full error envelopes; the restricted `mokama_app` run; the account-isolation and IST-rollover HTTP tests; the Redis-unavailable HTTP path; the migration and downgrade checks; and the full `make ci-tests` and exact-head CI. 19C-2 (TTS) and 19C-3 (voice flow) have not started, and 19A and 19B closure items are open.

## Batch 19C-1 closure record (2026-12-29)

**Verdict: STT PARTIAL.** The batch is not accepted for 19C-2. The blockers are listed below with the smallest correction for each. This record does not report Prompt 19 as complete.

### Evidence by layer (exact node IDs are in the files named)

- **Adapter and pure logic:** `tests/unit/test_stt_pricing.py` (10 nodes: rate, per-second ceiling, no invented expiry, fail-closed before effective date, naive clock refusal); `tests/unit/test_sarvam_wav.py` and `tests/unit/test_sarvam_provider.py`.
- **Upload boundary (unit):** `tests/unit/test_speech_upload.py` (23 nodes). Existing: valid locales, filename not trusted, unsupported language, non-multipart, missing boundary, extra field, duplicate and missing language parts, truncation, oversized body refused early, audio over limit, chunked intact delivery. Added this session: oversized filename, oversized part header, truncated final boundary (not completed), duplicate audio part, and a signature check that the reader takes no `Content-Length` input.
- **Integrated service (real PostgreSQL and Redis):** `tests/integration/test_ai_stt_service.py` (54 nodes collected; the mismatch test was replaced by four language tests, and 6 language and mixed nodes pass); `tests/integration/test_ai_stt_quota.py` (18 nodes). Cancellation, crash and stale-sweep cases are cited here, not duplicated.
- **Price lifecycle (section 2, A–G):** `tests/integration/test_ai_price_provisioning.py` (15 nodes), covering A (`test_a_missing_stt_price_refuses_with_zero_wire_calls`), B (`test_b_provisioned_price_permits_admission_and_is_bound_to_the_reservation`), C (`test_c_*`, three nodes), D (`test_d_concurrent_overlapping_versions_yield_exactly_one_row`, `test_d_concurrent_identical_provisioning_never_duplicates`), E (`test_e_history_keeps_the_original_price_after_a_successor_is_recorded`), F (`test_f_*`, four nodes), G (`test_g_persisted_price_survives_a_new_engine_and_admission_still_succeeds`).
- **Authenticated HTTP (`POST /api/v1/ai/stt`):** `tests/integration/test_ai_stt_http.py` (31 nodes after parametrisation). Covers the 401 before body read, disabled feature localised with no body read, consent refusals with zero wire calls, worker-only 403 before quota, language cases `or`, `hi`, `en`, language mismatch returning reviewable transcript only, identical replay never resubmitted, same key with different audio refused, cross-account independence, IST rollover, daily and concurrency limits, global concurrency at 16, Redis unavailable fail-closed, and provider UNKNOWN cases with no retry. Transcript non-persistence is checked across AI and audit tables.
- **Restricted runtime (`mokama_app`):** `tests/integration/test_ai_stt_restricted_runtime.py::test_stt_lifecycle_and_privilege_boundaries_under_mokama_app` (1 node). Column-scoped accounting UPDATE and the CHECK constraint on reservation amounts are proven. Grant inventory: `tests/integration/test_migrations.py::test_grants_change_only_on_reference_and_settings_and_downgrade_restores_them` and the new `test_ai_accounting_update_is_column_scoped`, both passing on a freshly migrated database.
- **Cancellation and crash recovery (section 7):** `tests/integration/test_ai_stt_recovery.py` (4 nodes): repeated cancellation during cleanup still records UNKNOWN and releases the lease; cancellation after provider answer keeps exposure; failed UNKNOWN persistence leaves recoverable in-flight evidence; late completion after expiry cannot double-settle.

### Language decision (section 4, D-19-K)

The primary Sarvam REST reference (fetched 2026-12-29) documents `language_code` as `null` when no language is detected, and `language_probability` only for auto-detected requests. The implementation follows this. The provider contract previously listed `unknown` as a response value; the reference does not, so the contract is corrected to say that a response containing `unknown` fails closed. Live confirmation is deferred.

### Validation run (service env, this session)

- Targeted set: 156 passed (STT pricing, upload, quota, service, HTTP, recovery, restricted runtime, price provisioning).
- Broad AI, Sarvam, migration, admin-security and runtime-grant set (`tests/unit/test_ai_*.py`, `tests/unit/test_sarvam_*.py`, `tests/integration/test_ai_*.py`, `test_migrations.py`, `test_admin_security.py`, runtime-grant tests): 641 passed, then 1 grant-inventory expectation was stale for column-scoped 0013 grants. The expectation was corrected to table-level truth, and the column matrix is now asserted separately. Both pass.
- `tests/integration/test_migrations.py`: 55 passed after the correction.
- Migration drill on `mokama_migrations_test` (`/tmp/m19_drill.py`): ALL DRILL STEPS PASSED, 79 tables after re-upgrade.
- `make check` (locked `.venv`): exit 0; ruff clean; format clean across 391 files; mypy clean across 391 files. Two mypy errors in the new recovery and HTTP test files were fixed with annotations, not suppressions.
- Recovery and HTTP files re-run after the annotation fixes: 35 passed.
- `git diff --check`: clean.

### Blockers (STT PARTIAL) and the smallest correction for each

1. **Operator price script has no direct test.** `scripts/provision_ai_price.py` refusal rules (no TTY, missing `PROVISION`, dry-run default) are not yet executed. Smallest correction: add refusal tests that drive the CLI with no TTY and with a wrong confirmation, and assert zero rows written.
2. **Section 6 lifecycle is one combined node.** The restricted-runtime test proves the lifecycle and denials in one node. Smallest correction: split it into separate success, UNKNOWN and recovery nodes under `mokama_app`, reusing the same helper.
3. **Section 5 IST and lease recovery are proven at service and quota level and in one HTTP rollover node.** Account-isolation HTTP evidence for a second session on the same account is present; a stale lease over HTTP is not yet proven. Smallest correction: one HTTP node where a stale lease cannot release a newer lease.
4. **Price review policy:** the stale-price policy in D-19-J is a proposal. The review interval is not approved by the owner. Smallest correction: owner confirms or sets the interval.
5. **Reconciliation of 19B and 19A residual items** (concurrent activation under real load, reconciliation replay after idempotency expiry, `budget.reconcile_unknown` route exposure, scratch-DB downgrade refusal, consent route under AI disabled) is outside 19C-1 and remains open under Prompt 19 closure.
6. **Final validation** (`make ci-tests` as a resumable background process, exact-head CI on py3.11 and py3.12, one PR to `main`) has not run. It is blocked until the blockers above close.

### Deferred live certification

No Sarvam call has been made. No real credential has been used. Language-mismatch behaviour, `unknown` response values, and any billing confirmation are unverified against live service and are deferred to live certification, which is not authorised in this batch.
