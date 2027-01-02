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
| Batch 19C-1 closure commit (the commit that adds the closure record; its hash is the branch head after this change) | **Authenticated STT: ACCEPTED, ready for 19C-2.** Final regression, `make check` (locked), docs check and migration drill recorded in the closure section. Consent race defect and STT stale-lease defect fixed. | See "Batch 19C-1 closure record". |
| Batch 19C-2 closure (documentation commit that adds the record; code in `3bfca76`, `1629f7e`, implementation `fd73ac4`) | **Authenticated TTS, notifications only: TTS ACCEPTED — READY FOR BATCH 19C-3.** Full suite 2,365 passed, coverage 86.71%; `make check`, `make docs-check`, migration evidence (0015, head) recorded in the closure section. Not production-enabled. | See "Batch 19C-2 closure record". |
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
| Batch 19C-2 private TTS cache and `POST /ai/tts` (notifications only) | IMPLEMENTED_VERIFIED (targeted; full-suite verdict in the 19C-2 record) | `app/modules/ai/{tts,tts_cache,tts_sources,feature_router}.py`, `app/modules/scheduler` (`TTS_CACHE_SWEEP`) | `test_ai_tts_service.py` (18), `test_ai_tts_http.py` (9), `test_scheduler_tts_sweep.py` (3), `test_ai_tts_policy.py` (27) |
| Batch 19C-3 voice draft flow, dispute-assistance route | NOT_STARTED | — | — |

### Not started (privacy, providers, features)

NOT_STARTED: the voice draft flow (19C-3); authenticated voice routes are STT (19C-1) and TTS (19C-2, notifications only, job-summary TTS a tracked follow-up); dispute assistance; duplicate detection; feedback and evaluation routes; admin usage and cost reporting (Prompt 18 `GET /admin/ai/usage` exists, but Prompt 19 cost reporting does not); the 40-case acceptance inventory; final documentation. Consent, redaction and optional evaluation retention are implemented (Batch 19A, see above). Adapter code for STT, TTS and the LLM exists offline but is not yet wired to any route.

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
0. **Batch 19B async job-parse integration: done (see the section above). Authenticated STT: accepted (19C-1). Authenticated TTS (19C-2): implemented, see the 19C-2 record. Voice draft flow (19C-3): not started.**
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

## Batch 19C-1 status (authenticated STT runtime): superseded by the closure record below

Committed on `arena/0cd79aa4-mokama-v1`: `653484c` (pricing, daily quota, leases, bounded upload reader), `e5ff92b` (`transcribe_speech` service and `POST /api/v1/ai/stt`), `58790b5` (mypy fixes).

Evidence so far (service env loaded):
- Adapter and unit: `tests/unit/test_stt_pricing.py` (10), `tests/unit/test_speech_upload.py` (18), `tests/unit/test_sarvam_*.py` and `tests/unit/test_ai_*.py` in the 354-test focused run.
- Integrated service over real PostgreSQL and Redis, with scripted transport: `tests/integration/test_ai_stt_service.py` (51 passed). Covers UNKNOWN preservation, cancellation after submission, crash after a durable attempt, and the status-code and timeout retry rules.
- Quota: `tests/integration/test_ai_stt_quota.py` (18 passed).
- HTTP smoke: `POST /api/v1/ai/stt` is registered and returns 401 before the body is read when unauthenticated.
- `make check` exits 0 (ruff, format, mypy over 385 files).

Not yet done for 19C-1: the STT price version is still a Python function, not a DB row (missing or expired prices fail closed); ASGI tests for authorized success and the full error envelopes; the restricted `mokama_app` run; the account-isolation and IST-rollover HTTP tests; the Redis-unavailable HTTP path; the migration and downgrade checks; and the full `make ci-tests` and exact-head CI. 19C-2 (TTS) and 19C-3 (voice flow) have not started, and 19A and 19B closure items are open.

## Batch 19C-1 closure record (final narrow closure, 2026-12-29)

**Verdict: STT ACCEPTED, READY FOR BATCH 19C-2** (subject to the regression and gate results recorded at the end of this section, which are the evidence for this verdict). This verdict covers Batch 19C-1 only. It does not report Prompt 19 as complete, and it does not start TTS (19C-2) or the voice flow (19C-3).

Remaining Prompt 19 work and the deferred items are listed at the end of this section. None of them is a blocker for 19C-2 under the closure directive.

### Closure items and their evidence

**1. D-19-J price review policy (owner-approved).** Pure policy: `tests/unit/test_ai_price_review.py` (13 nodes). Stale at 00:00 IST on the 90th calendar day after `verified_on`; an earlier explicit expiry wins; the staleness boundary wins over a later expiry; closures can shorten and never extend a window; naive clocks refused; future verification not admissible before its IST day; the intro cutoff `2027-01-01T00:00:00+05:30` is preserved; no 2027 replacement pricing is invented. `tests/unit/test_stt_pricing.py::test_speech_price_has_no_invented_expiry_and_is_not_the_llm_window` was updated to the approved boundary (it had asserted admissibility on 2027-06-01, which D-19-J deliberately changes). Executed against PostgreSQL: `tests/integration/test_ai_price_lifecycle.py::test_stale_price_refuses_admission_with_zero_wire_calls_and_no_leaked_quota` (zero provider submissions, no leaked quota or reservation), `::test_staleness_keeps_existing_accounting_and_reconciliation_possible` (earlier accounting unchanged; reconciliation of an UNKNOWN reservation still succeeds after staleness), and `::test_database_window_matches_the_python_effective_end` (the database window and the Python window agree for the STT and introductory versions).

**2. Price lifecycle, scenarios A to H** (synthetic successor rates only; no official rate was invented). `tests/integration/test_ai_price_lifecycle.py` (7 nodes):
- A (initial provisioning) and B (settlement against that version): `::test_price_is_provisioned_settled_reverified_and_replaced_with_history_intact`.
- C (reverification) and the refusal of a changed rate or an older verification: `::test_reverification_refuses_changed_rates_and_older_verification`.
- D (future successor, synthetic rate) and E (correct version on each side of each boundary): same node as A and B.
- F (historical immutability): same node, original reservation identity, price version, actual and authoritative amounts unchanged after the successor.
- G (no overlap, including concurrent operators): `::test_no_overlap_under_sequential_or_concurrent_operator_actions`. A raw overlapping row is refused by the database. Two operators racing to replace the same predecessor yield exactly one winner.
- H (unauthorised runtime refused): `::test_runtime_identity_cannot_replace_reverify_suspend_or_rewrite_price_history`. Identity asserted as `current_user` and `session_user` = `mokama_app`; every direct write to versions and closures is refused by privilege; the operator functions fail at their first write under the runtime role.
- Existing evidence cited, not duplicated: `tests/integration/test_ai_price_provisioning.py` (15 nodes) covers the intro round-trip, overlap refused by the database trigger, adjacent versions allowed, immutability, fail-closed selection, and the concurrent provisioning cases (A to G of the price acceptance list).

**3. Operator refusal evidence** (`scripts/provision_ai_price.py`, real subprocess and real PostgreSQL): `tests/integration/test_ai_price_operator.py` (8 nodes). No interactive terminal is driven by a pipe (`no_tty`). A wrong word and an empty word are driven through a pseudo-terminal, so the refusal comes from the typed confirmation itself, and the test asserts that the `Type PROVISION` prompt was reached. Each refusal creates zero rows, changes no active price (the replacement cases seed an active price first), writes no `ai.price%` audit row, and discloses no secret (the operator URL carries a synthetic password that never appears on stdout or stderr). The dry-run default and the missing migration URL are also covered.

**4. Restricted runtime (`mokama_app`).** `tests/integration/test_ai_stt_restricted_runtime.py::test_stt_lifecycle_and_privilege_boundaries_under_mokama_app` (1 node) is kept as one combined node because it proves the full sequence in one connection: identity (`current_user` and `session_user` are `mokama_app`); confirmed success (reservation `committed`); UNKNOWN after a read timeout (exposure kept at the full bound); recovery through expiry (both UNKNOWN attempts preserved, reservations `committed`, `unknown`, `unknown`, and unknown total `2 × RESERVED_BOUND`); and refused privileges on every price, reservation, attempt and counter write that the runtime must not perform. Price lifecycle denials are in `test_ai_price_lifecycle.py::...runtime_identity...`.
- **Residual, deferred (not exposed by any route):** `mokama_app` holds the column-scoped UPDATE that settlement needs on `ai_reservations`. At the database level this grant also permits the state transitions that reconciliation performs. `budget.reconcile_unknown` is internal and no route exposes it. A database-level guard for it is the deferred `budget.reconcile_unknown` item below.

**5. Authenticated ASGI stale-lease HTTP scenario** (real Redis and PostgreSQL, existing Sarvam adapter over `httpx.MockTransport`, synchronised on events rather than sleeps): `tests/integration/test_ai_stt_http.py::test_http_superseded_owner_cannot_start_a_retry_or_release_the_newer_lease` (a superseded owner's retry is refused before any provider call; the newer owner succeeds; reservations `committed` and `released`; quota `(2, 2)`) and `::test_http_submitted_attempt_of_superseded_owner_keeps_unknown_exposure` (a superseded owner's submitted read-timeout keeps UNKNOWN exposure at the full bound). The defect reproduced before the fix: the superseded owner's retry reached the provider. Fixed by `_require_lease` in `app/modules/ai/speech.py` (before each attempt) and `stt_lease_held` in `app/modules/ai/quota.py`.

**Defect found during the final regression and fixed (authorization, 19A consent).** `tests/integration/test_ai_consent_races.py::test_7_evaluation_withdrawal_races_grant_history_alternates` failed intermittently (2 of 5 isolated runs before the fix). The cause: consent rows took `created_at` from the database default, which is the start time of the transaction, while the account lock serialised commit order. Two transactions could therefore be stamped out of commit order, and the latest consent row (which decides whether AI processing is granted) could be the wrong one. Fix: `app/modules/ai/consent.py` stamps `created_at` with `func.clock_timestamp()` at insert time, which runs after the exclusive account lock is held (both `grant` and `withdraw`). Verified: 6 of 6 and then 10 of 10 repeated runs of test 7, and 9 of 9 for the whole file on each of 6 repeats.

**6. Complete regression, `make check`, docs and migration drill.** See the validation list below.

### Language decision (section 4, D-19-K)

Unchanged from the earlier record. `tests/integration/test_ai_stt_service.py` covers the language cases (6 nodes selected by `-k "language or mixed"`): structurally valid transcript with a detected and requested mismatch is reviewable, not a failure; a documented null detected language is not malformed; no automatic downstream submission; no resubmission; no fabricated translation or confidence; accounting independent of acceptance. Synthetic Odia, Hindi, English and mixed fixtures test logic only. No native-speaker quality is claimed.

### Migration and schema (0013, unmerged; no merged migration changed)

- New table `ai_price_closures`: one append-only closure per price version, foreign key `RESTRICT`, closure must end after the version starts, immutable, `mokama_app` SELECT only. The overlap trigger uses the closure-aware window end (the earliest of explicit expiry, staleness instant and closure).
- Runtime grants on `ai_price_versions` and `ai_price_closures` are SELECT only. Accounting UPDATE is column-scoped (D-19-L).
- `tests/integration/test_migrations.py`: the expectation allow-lists now include `ai_price_closures` SELECT (both the grant-inventory assertion and the existing-reads assertion). `test_ai_accounting_update_is_column_scoped` passes.
- Migration drill on `mokama_migrations_test` (`/tmp/m19_drill.py`, `DRILL_DB=mokama_migrations_test`): ALL DRILL STEPS PASSED, 80 tables after re-upgrade. Re-run in the rebuilt sandbox on `4d53822`: `alembic upgrade head`, `downgrade 0011`, `upgrade head`, `alembic check` exit 0, no new operations (log `/tmp/migration_drill_rerun.log`). The drill script `/tmp/m19_drill.py` was lost in the reset; the steps above are the recorded procedure. The database had to be created first (it did not exist in this sandbox).

### Validation (final tree)

- Unit: `tests/unit/test_ai_price_review.py` 13 passed; `tests/unit/test_stt_pricing.py` and `tests/unit/test_ai_pricing.py` passing.
- Operator refusals: 8 passed. Lifecycle: 7 passed. Restricted runtime: 1 passed. Provisioning: 15 passed. Consent races: 9 passed (test 7 repeated 10 of 10).
- **Complete regression on the final tree** (one run, no combined selections): command selection `tests/unit/test_ai_*.py`, `tests/unit/test_sarvam_*.py`, `tests/unit/test_stt_pricing.py`, `tests/unit/test_speech_upload.py`, `tests/integration/test_ai_*.py`, `tests/integration/test_migrations.py`, `tests/integration/test_admin_security.py`, `tests/integration/test_prompt18_runtime_grants.py`, `tests/integration/test_auth_runtime_role_refresh_replay.py`. Collection: 673 nodes. **Result: 673 passed, 0 failed, exit 0** (12 min 35 s). This is a fresh run on commit `4d53822` in the rebuilt sandbox (log `/tmp/regression_19c1_rerun.log`, not persisted). The earlier log `/tmp/ai_regression_run3.log` was lost in the sandbox reset and is not cited as evidence.
- `make check VENV=/tmp/lockvenv` (locked environment): exit 0; ruff lint and format clean; mypy strict clean across 394 files. Ten strict-typing errors in two new test files were fixed by correcting annotations and removing `type: ignore` comments that became unnecessary; none were added or suppressed.
- `make docs-check VENV=/tmp/lockvenv`: all 9 documentation checks pass. Both gates were re-run in the rebuilt sandbox on `4d53822` in this session: `make check VENV=/tmp/lockvenv` exit 0 (394 files, mypy clean; log `/tmp/make_check_rerun.log`) and `make docs-check VENV=/tmp/lockvenv` exit 0 (9 of 9; log `/tmp/docs_check_rerun.log`). `docs/FULL_GUIDE_for_humans.md` was regenerated with `scripts/rebuild_guide.py` because the canonical `/ai/stt` row changed.
- `git diff --check`: clean on the committed tree (see the commit record).

### Deferred items (visible; not blockers for 19C-2)

- 19A residuals: restricted lifecycle beyond STT; deletion through projections; independent downgrade drills; route matrix confirmation; scratch-DB downgrade refusal for AI accounting, consent and evaluation history; reconciliation route security while AI is disabled; retention and backup limits without a physical-erasure claim.
- 19B residuals: concurrent price-version activation under real load (partly covered by the lifecycle G node); reservation recovery versus submission; reconciliation versus admission; reconciliation replay after idempotency expiry; `budget.reconcile_unknown` database-level guard (see item 4).
- Repository-wide `make ci-tests`, exact-head CI on py3.11 and py3.12, and the final PR against `main`.
- Live Sarvam certification of STT (language handling, `unknown` response values, billing). No Sarvam call has been made, and no real credential has been used.

### Prohibited actions in this batch (observed)

No live Sarvam request, no provider expenditure, no new dependency, no TTS, no voice flow, no `main` change, no force-push, no PR, no merge, no Prompt 20. Production consent copy remains deferred.

## Batch 19C-2 preflight (TTS, recorded 2026-12-29; no TTS code written)

Verified primary sources (fetched in this session):
- REST reference `https://docs.sarvam.ai/api-reference/text-to-speech/convert`: `POST https://api.sarvam.ai/text-to-speech`; `text` 1 to 2,500 characters; `bulbul:v3` speakers include `shubh`; `enable_cached_responses` defaults to false; `output_audio_codec` defaults to wav; `speech_sample_rate` default 22050; response `audios` is a list of base64 strings. This matches `app/modules/ai/sarvam/contract.py`.
- Overview `https://docs.sarvam.ai/api/api-guides-tutorials/text-to-speech/overview`: language codes include `en-IN`, `hi-IN` and `od-IN`, as the contract maps them. Set `model` explicitly.
- Pricing `https://docs.sarvam.ai/api/getting-started/pricing.md`: Text to speech, pay-as-you-go, per 1,000 characters, rounded to the nearest character: Bulbul v3 ₹3.00; Bulbul v4 Flash ₹2.00. No TTS introductory-pricing note or expiry appears on this page.

Decisions this preflight surfaces (owner input needed before implementation):
1. No TTS price row exists. The verified rate above would be provisioned through `scripts/provision_ai_price.py` with owner approval, not added silently.
2. Bulbul v4 Flash is not approved by the contract. Odia availability on v4 Flash is reported by a secondary source only and is not verified here. The contract stays on `bulbul:v3`.
3. Scope of text sources. Part I names notifications (`POST /ai/tts`, cached by text hash). Prompt 19 also names job summaries in Odia and Hindi. Odia copy must be native-verified (Part I; standing prohibition on machine-translated Odia). No approved Odia template exists.
4. Cache retention. Part M requires retention for derived AI data. The storage protocol has no delete method, and no cache index table exists yet.
5. Consent purposes. The contract should say whether TTS requires the same two purposes as STT (`AI_PROCESSING` and `VOICE_PROCESSING`).

The 19C-2 contract text is not in the repository. Implementation waits for the owner's confirmation of these points.

## Batch 19C-2 implementation record (TTS, notifications only, 2026-12-29)

Scope, as approved in D-19-M: `POST /api/v1/ai/tts` speaks only the caller's own authorized notifications in `en`, `hi` and `or`, using the Bulbul v3 `shubh` speaker. Text is resolved on the server; the request body accepts a notification identity only (`extra=forbid`). No arbitrary text, no proxy, no automatic translation. Job-summary TTS is a tracked follow-up (D-19-M item 2), not activated.

### What was built

| Area | Where | Evidence |
|---|---|---|
| Route, `no-store` `audio/wav`, `AI_UNAVAILABLE` fallback | `app/modules/ai/feature_router.py` | `tests/integration/test_ai_tts_http.py` (9 passed, real ASGI) |
| Engine: consent pre-check, quota, cache, reservation, lease, breaker, provider, settlement, storage, activation | `app/modules/ai/tts.py` | `tests/integration/test_ai_tts_service.py` (18 passed, real PostgreSQL, Redis and local storage) |
| Keyed cache digest, lifecycle, bounded resumable sweep | `app/modules/ai/tts_cache.py` | service tests above; `tests/unit/test_ai_tts_policy.py` (27 passed) |
| Source registry (notification only; others refused) | `app/modules/ai/tts_sources.py` | unit and service tests; contact-detail and control-character refusal |
| Private index table `ai_tts_audio` (migration `0014`) | `app/db/migrations/versions/0014_ai_tts_audio.py`, `AITtsAudio` | migration drill and `alembic check` clean; allowlists in `tests/integration/test_migrations.py` |
| Storage `delete_final` (idempotent; traversal and symlink safe) | `app/modules/users/storage.py` | `test_local_delete_*` in `tests/unit/test_ai_tts_policy.py` |
| Hourly sweep on the existing scheduler (`TTS_CACHE_SWEEP`, Mode B) | `app/modules/scheduler/{manifest,recurrence,handlers}.py` | `tests/integration/test_scheduler_tts_sweep.py` (3 passed); scheduler suites pass |
| TTS price `sarvam-bulbul-v3-tts-payg` (₹3.00 / 1,000 characters = 3,000 micro-INR per character) | `app/modules/ai/pricing.py`, `price_provisioning.py` | `test_tts_cost_is_exact_per_character...`, `test_tts_price_record...` |
| Consent withdrawal invalidates the account's TTS audio in the same transaction | `app/modules/ai/consent.py` | service test `test_withdrawing_voice_consent_denies_hits_and_invalidates_the_audio` |

### Defects found and fixed during this batch

1. Migration `0014` guard trigger built its identity check as a row constructor, so every UPDATE failed with a boolean type error. Fixed to an `OR`-joined predicate. The database function was rebuilt by downgrade to `0013` and upgrade to `0014`.
2. Cache-hit path left an expired `active` row holding the one-live-row-per-digest slot, so generation at the expiry instant returned `generation_in_progress`. Fixed: `tts_cache.expire_stale_for` invalidates the expired row on the serve path (reason `expired`).
3. Scheduler handler was wrapped by the `lru_cache` decorator meant for `production_registry`, so the registry could not hash its context. Decorator restored.
4. Scheduler handler returned `ctx.done(...)`, which does not exist on `SelfManagedContext`. Now returns `HandlerResult(result=counts)`.
5. Hourly entity id was per day, colliding with `uq_scheduled_actions_active_entity` (one pending or running action per action type and entity). Now per hour.

### Verified behaviour (named by test)

- Privacy: the wire request carries only the approved contract fields, `enable_cached_responses` is `false`, and the stored key is a random `final/<64 hex>` that contains no notification identity. The provider receives text resolved server-side, never a client-supplied string.
- Budget and kill switch: a disabled feature and a missing price both refuse before any submission. A proven-unsent failure releases its reservation. An unknown outcome keeps its exposure (`unknown_outcome`).
- Quota: `TTS_HOURLY` (60 per rolling hour) is charged before the cache lookup, so cache hits count. Verified over HTTP by filling the real counter to the limit: the next request, including a cache hit, returns `AI_RATE_LIMITED` with `Retry-After` and submits nothing.
- Consent: a missing `voice_processing` grant returns 403 `AI_CONSENT_REQUIRED` before any reservation or submission. Withdrawal invalidates the audio in the same transaction and denies the next hit.
- Fallback: provider failures return `AI_UNAVAILABLE` JSON, never partial audio. Storage write failure invalidates the entry.
- Cache: one generation, then hits serve the same bytes without a second submission. A hit never extends `expires_at`.
- Retention: `expires_at` is exactly `created_at + 30 days`. One microsecond before expiry the audio serves; at the instant it is refused and regenerated.
- Sweep: expired audio is invalidated and physically deleted; a second pass is a no-op. A failed deletion keeps `deletion_state = pending` with backoff and retries until confirmed. Orphaned pending entries are invalidated. Source-deleted audio is invalidated.
- Database: the trigger refuses DELETE and identity or expiry changes, including for the owning role.
- Accounting: the sweep and deletion never write to `ai_budget_counters`, `ai_reservations` or `ai_attempts` (the counters are unchanged across a sweep).
- Storage deletion: a missing object is success; keys outside `final/` and malformed identities are refused; a planted symlink is unlinked as a link and its target is never touched.

### Known residuals (recorded, not hidden)

- **Consent race on hit (closed in the 19C-2 closure).** A withdrawal committed between the consent pre-check and the cache-hit re-check is refused at the hit. The quota charge made for that request is now released through the token-owned refund (`tts.synthesize_notification`). Evidence: `tests/integration/test_ai_tts_consent_race.py`.
- **Platform default rate limit.** The platform's default per-account limit (60 per minute, `app/core/ratelimit.py`) sits in front of every authenticated route. It fires before the hourly AI quota in a burst. The HTTP quota test therefore fills the AI counter directly, as the STT suite does; the AI quota's own behaviour is verified against the real counter.
- **Implementation choices**: per-recipient cache scoping (D-19-M A), generation-anchored expiry (D-19-M B, migration `0015`), and the hourly sweep (D-19-M C) are owner-approved decisions, recorded in D-19-M. No label remains awaiting owner confirmation.
- **Not activated:** job-summary TTS (D-19-M item 2); production provisioning of the TTS price (dev and test only); no live provider call, no spend.

### Validation

- `make check VENV=/tmp/lockvenv`: exit 0 (ruff lint, ruff format, mypy: 401 files, no issues).
- Targeted runs: 148 passed across the TTS, consent, quota, retention and STT HTTP suites; scheduler and migration suites pass after the fixes above.
- Full suite with coverage (`--cov-fail-under=85`), final tree: **2,342 passed, 0 failed, exit 0, coverage 86.65%** (`/tmp/full_suite_19c2_rerun.log`, 48 min 20 s).
- Gate defects found by the full run and fixed: `test_requests_grants.py` asserted 77 tables. The database held 79 at `0013` (migration `0013_ai_module` creates six AI tables, not four) and 80 at `0014`. The assertion now states the verified count and the reason. No other test pins a table count.

### Verdict

**19C-2 TTS: IMPLEMENTED AND VERIFIED for notifications only, with the residuals listed above. Not production-enabled.** Activation remains gated by owner review of the job-summary follow-up and production price provisioning. The implementation choices in D-19-M are owner decisions (closure A to E), not pending items. No live provider call and no spend occurred.

## Batch 19C-2 closure record (TTS, notifications only, 2026-12-29)

Closure commits on `arena/0cd79aa4-mokama-v1`, on top of the 19C-2 implementation `fd73ac4`: `3bfca76` (consent race refund, migration `0015`, closure tests), `1629f7e` (S3 deletion key rule and its test), and the documentation commit that adds this record. The exact pushed head is stated in the verdict below.

### Verdict

**TTS ACCEPTED — READY FOR BATCH 19C-3**

Exact pushed head: the documentation commit that introduces this record. Its SHA is reported with the push and verified equal to `origin/arena/0cd79aa4-mokama-v1`.

Scope is unchanged: notification TTS only, `en`, `hi` and `or` from the reviewed catalogue, speaker `shubh`, authenticated owner-only access. Job-summary TTS is a mandatory tracked follow-up and is not activated. No live provider call, no real spend, no production activation, no `main` change, no PR, no merge, no 19C-3.

### Closure items and evidence

1. **Owner decisions recorded.** D-19-M records A (per-recipient cache isolation), B (30 days from successful generation via durable `generated_at`), C (hourly `TTS_CACHE_SWEEP` under SELF_MANAGED), D (serving a valid cached entry during provider unavailability, only under the listed conditions; an explicitly disabled feature rejects everything), and E (`.local/` ignored; no generated audio committed). The "awaiting owner confirmation" labels are removed from `DECISIONS.md`, this tracker and `HANDOVER.md`.

2. **Consent/quota race (defect found and fixed).** Before the fix, a withdrawal committed between the read-only consent pre-check and the cache-delivery re-check was refused, but the TTS quota charge made at admission was not released. The fix (`app/modules/ai/tts.py`, `synthesize_notification`) releases that request's own charge through the existing token-owned `quota.refund` on any failure before delivery. Nothing downstream runs after that failure, so no provider request, reservation, or audio exists. The refund removes only the matching token, so it never touches a concurrent legitimate charge, and a repeated refund is a no-op.
   - Deterministic injection: the withdrawal commits in its own task (a concurrent request's transaction) after the cache read returns the audio as active and before the service's own consent re-check. An earlier draft injected the withdrawal before the read; that path is caught by the existing `_generate` refund and did not exercise the new code, so it was discarded.
   - Mutation check: with the new refund removed, `test_withdrawal_before_delivery_refuses_and_releases_only_its_own_charge[AI_PROCESSING]`, `[VOICE_PROCESSING]` and `test_concurrent_legitimate_charge_survives_the_refused_request_refund` fail. With the fix restored, all 7 race tests pass.
   - Withdrawal after a potentially billable provider submission is not treated as zero expenditure. That path is unchanged: the charge stays and the reservation settles or stays UNKNOWN.

3. **Withdrawal, re-grant and no revival (both purposes).** `test_withdraw_regrant_then_new_identity_and_no_revival_of_the_old_audio[AI_PROCESSING]` and `[VOICE_PROCESSING]` verify: grant, generate, withdraw one required purpose, immediate `AI_CONSENT_REQUIRED` with no provider submission, re-grant before physical deletion, a new random object and identity on the next generation, the invalidated row refused by `tts_cache.activate` (returns False), and a sweep that deletes only the old object while the replacement remains readable and serves as a private hit with no new submission.

4. **Outdated consent version.** `test_outdated_consent_notice_version_cannot_serve_cached_audio` shows that after the catalogue version changes, a cached entry returns `AI_CONSENT_VERSION_OUTDATED` before any charge, delivery or provider submission.

5. **Retention anchored to generation (D-19-M B).** Migration `0015_ai_tts_generation_anchor` adds `generated_at`, makes `expires_at` nullable, and requires `expires_at = generated_at + 30 days` on an active row. Retention is written once, by the pending-to-active transition in `tts_cache.activate`. The database guard refuses any other write to `generated_at` or `expires_at`, including on invalidated or never-generated rows, which the first version left to a CHECK. Evidence: `test_retention_clock_starts_at_generation_not_at_admission` (admission at 10:00, generation at 10:12: expiry is generation plus 30 days), `test_pending_entry_carries_no_retention_instant_before_generation` (a pending row with a retention instant is refused by `ai_tts_retention_anchor`), and the restricted-role test below. The downgrade is refused while rows exist that the 0014 window would reject; it restores the exact 0014 guard before dropping the column. The upgrade is refused over existing rows.

6. **Schema and migration inventory.** See the next section.

6a. **Storage deletion extension.** `S3Storage.delete_final` previously accepted any `final/` key. It now applies the same random 64-hex basename rule as `LocalStorage` (`1629f7e`), so a malformed key cannot name another object. A missing object is success. `tests/unit/test_storage_s3_delete.py` checks the bucket and key sent, the repeated delete, and refusal of 10 malformed or foreign keys before any client call. A mutation that restores the prefix-only rule fails 7 of those cases.

7. **Restricted runtime role.** See "Privilege reconciliation" below.

8. **A–Z matrix.** See below. The closure's lettered list is not stored in the repository, so the A–Z mapping here is this batch's own mapping of the TTS requirements. It reuses existing node IDs, and each row states its limitation.

### Schema and migration inventory (fresh scratch database, `mokama_schema_scratch_test`)

Each step was an `alembic upgrade` on a freshly created scratch database, counted in `public`:

| Revision | Application tables | Alembic version table | Extension-owned tables |
|---|---|---|---|
| `0011_safety_report_urgency` | 72 | yes | none |
| `0012_hourly_attendance_findings` | 73 | yes | none |
| `0013_ai_module` | 79 | yes | none |
| `0014_ai_tts_audio` | 80 | yes | none |
| `0015_ai_tts_generation_anchor` (head) | 80 | yes | none |

- Migration additions: `0013` adds six AI tables (`ai_price_versions`, `ai_price_closures`, `ai_budget_counters`, `ai_reservations`, `ai_attempts`, `ai_evaluation_records`). `0014` adds `ai_tts_audio`. `0015` adds no table: it adds the `generated_at` column, the `ai_tts_retention_anchor` check, the guard function body, and the column grant.
- ORM-registered application tables (`Base.metadata`): 80. Physical application tables at head: 80. The two name sets are identical (none missing, none extra).
- The 80 is re-derived from the migrations and the ORM, not adjusted to match a test.
- `alembic heads`: single head `0015_ai_tts_generation_anchor`. `alembic check` at head: "No new upgrade operations detected", exit 0.
- Downgrade refusal with populated facts: a pending row (no retention instant) was inserted on the scratch database with FK checks disabled, for this check only. `alembic downgrade 0014_ai_tts_audio` exited 1 with "refusing to downgrade AI TTS retention anchor"; the revision stayed at `0015`. The row was then deleted, the downgrade succeeded (exit 0), the re-upgrade to head succeeded (exit 0), and `alembic check` was clean (exit 0).
- The existing migration suite passes on `mokama_migrations_test` (round trip, autogenerate-diff, privilege allowlists, and the head assertions moved to `0015`).

### Privilege reconciliation

`test_tts_lifecycle_and_privilege_boundaries_under_mokama_app` (`tests/integration/test_ai_tts_restricted_runtime.py`) runs every TTS step on an engine that authenticates as `mokama_app`, and asserts `current_user` and `session_user` both equal `mokama_app`. Steps executed as the runtime role: source resolution, consent lookup, price lookup, reservation and attempt, submission, settlement, publication (pending to active, which writes `generated_at` and `expires_at` under the `0015` column grant), cache hit, consent withdrawal and invalidation, the scheduled sweep (physical deletion), and UNKNOWN handling (a read timeout keeps the reservation UNKNOWN).

Denials, each in its own transaction and matched on its exact cause:
- `DELETE FROM ai_tts_audio`, `UPDATE ai_tts_audio SET cache_digest`, `DELETE FROM ai_price_versions`, `DELETE FROM ai_attempts`, `DELETE FROM ai_reservations`, `UPDATE ai_budget_counters SET limit_micro_inr`: "permission denied" (no grant).
- `UPDATE ai_tts_audio SET expires_at = expires_at + 1 day` and `SET generated_at = now()`: "retention instant is immutable" (granted column, refused by the guard).

No broad runtime privilege was added. The only new grant is column-scoped `UPDATE (generated_at, expires_at)` on `ai_tts_audio`.

### A–Z matrix (existing node IDs; `tests/` paths; PASS / PARTIAL / FAIL)

Node IDs are shown without the module prefix when the file is unambiguous. Full IDs are in the test modules named in each row.

| Item | Requirement | Status | Node IDs and executed assertions | Limitation |
|---|---|---|---|---|
| A | Authenticated endpoint only | PASS | `test_ai_tts_http.py::test_http_requires_authentication` (401, nothing submitted) | none |
| B | Own authorised notifications only; foreign and missing are indistinguishable | PASS | `test_ai_tts_service.py::test_another_users_notification_is_not_found_and_spends_nothing`, `::test_missing_notification_is_indistinguishable_from_a_foreign_one`, `test_ai_tts_http.py::test_http_another_users_notification_is_404_and_submits_nothing` | none |
| C | Server-side text resolution; no arbitrary text; strict request body | PASS | `test_ai_tts_http.py::test_http_rejects_unknown_fields_and_missing_identity`; `tests/unit/test_ai_tts_policy.py::test_only_the_notification_source_kind_is_registered` | none |
| D | en, hi, or from the reviewed catalogue; no machine translation | PARTIAL | `test_ai_tts_http.py::test_http_generates_private_wav_then_serves_a_hit_without_a_submission`; `tests/unit/test_ai_tts_policy.py::test_digest_changes_with_every_identity_field` (locale `or`) | No native-review record for Odia is in the repository. Odia here is the existing reviewed notification catalogue. Job-summary Odia needs native review and is deferred. |
| E | `shubh`, `bulbul:v3`, WAV 22,050 Hz, provider caching disabled | PASS | `test_ai_tts_service.py::test_real_adapter_sends_the_approved_request_and_returns_decoded_wav` asserts `speaker == shubh`, `model == bulbul:v3`, `language_code == hi-IN`, `enable_cached_responses is False`, `speech_sample_rate == 22050`, `output_audio_codec == wav` | Wire request checked against a fake transport; no live call |
| F | Cache key hash(text, language, voice) with per-recipient isolation (D-19-M A) | PASS | `tests/unit/test_ai_tts_policy.py::test_digest_changes_with_every_identity_field` (includes `account`, source, locale, speaker, model, rate); `::test_digest_is_keyed_so_a_guess_cannot_be_confirmed_without_the_secret` | none |
| G | Private storage, random keys, authorised access only | PASS | `test_ai_tts_http.py::test_http_stored_object_is_private_and_not_the_request_path`; `tests/unit/test_ai_tts_policy.py::test_local_delete_refuses_keys_outside_final_and_malformed_identities`; `tests/unit/test_storage_s3_delete.py::test_malformed_or_foreign_keys_are_refused_before_any_client_call` (S3 uses the same key rule) | S3 deletion verified against a fake client only, not a real bucket |
| H | Rate limit 60 per rolling hour, cache hits included | PASS | `test_ai_tts_http.py::test_http_quota_includes_cache_hits` | The platform per-minute limiter fires first in a burst; the test fills the hourly counter directly |
| I | Both AI_PROCESSING and VOICE_PROCESSING required | PASS | `test_ai_tts_service.py::test_missing_voice_consent_is_refused_before_any_submission`; `test_ai_tts_consent_race.py::test_withdrawal_before_delivery_refuses_and_releases_only_its_own_charge[AI_PROCESSING]` and `[VOICE_PROCESSING]` | none |
| J | Consent enforced on every hit, before submission and before delivery | PASS | `test_ai_tts_service.py::test_withdrawing_voice_consent_denies_hits_and_invalidates_the_audio`; `test_ai_tts_consent_race.py::test_withdraw_regrant_then_new_identity_and_no_revival_of_the_old_audio[AI_PROCESSING]` and `[VOICE_PROCESSING]` (immediate denial, no provider call) | none |
| K | Refusals: 403 AI_CONSENT_REQUIRED, 409 AI_CONSENT_VERSION_OUTDATED; no spend | PASS | `test_ai_tts_http.py::test_http_missing_voice_consent_returns_403_and_submits_nothing`; `test_ai_tts_consent_race.py::test_outdated_consent_notice_version_cannot_serve_cached_audio` (409, no charge, no submission) | none |
| L | Withdrawal race releases only its own charge, with no audio or provider call (closure item 2) | PASS | `test_ai_tts_consent_race.py::test_withdrawal_before_delivery_refuses_and_releases_only_its_own_charge[AI_PROCESSING]`, `[VOICE_PROCESSING]`. Mutation check: these fail with the fix removed | The race is injected deterministically at the read-to-recheck window, not by thread timing |
| M | A concurrent legitimate charge is never refunded | PASS | `test_ai_tts_consent_race.py::test_concurrent_legitimate_charge_survives_the_refused_request_refund` (the legitimate token remains in the window) | none |
| N | Repeated refund of one charge is idempotent | PASS | `test_ai_tts_consent_race.py::test_repeated_cleanup_of_one_charge_removes_it_once`; existing `tests/integration/test_ai_stt_quota.py::test_refund_is_idempotent` | none |
| O | Redis failure during compensation: refusal still reaches the caller; over-count, never over-credit | PASS | `test_ai_tts_consent_race.py::test_redis_failure_during_compensation_keeps_the_refusal_and_over_counts` (the original `AI_CONSENT_REQUIRED` surfaces; the warning `ai_quota_refund_failed` is logged; the unreleased charge remains) | The over-count lasts until the rolling window expires |
| P | Withdraw, re-grant, old audio never revived, new identity, cleanup never deletes the replacement; both purposes (closure lifecycle) | PASS | `test_ai_tts_consent_race.py::test_withdraw_regrant_then_new_identity_and_no_revival_of_the_old_audio[AI_PROCESSING]`, `[VOICE_PROCESSING]` | none |
| Q | Monthly ₹800 TTS allocation, not a new budget | PASS | `tests/unit/test_ai_tts_policy.py::test_tts_is_billed_at_the_monthly_tts_allocation_not_a_new_budget` | none |
| R | ₹3.00 per 1,000 characters, exactly 3,000 micro-INR per billable character | PASS | `tests/unit/test_ai_tts_policy.py::test_tts_cost_is_exact_per_character_at_three_rupees_per_thousand`, `::test_tts_price_record_is_the_verified_pay_as_you_go_version`; operator dry run and scratch apply (see below) | The scratch apply is a development database, not production |
| S | D-19-J 90-day verification window | PASS | `tests/unit/test_ai_tts_policy.py::test_tts_price_is_admissible_on_its_verification_day_and_stale_after_d19j_window` | none |
| T | Missing or stale price: zero submission | PASS | `test_ai_tts_service.py::test_missing_price_refuses_with_zero_submission` | none |
| U | Kill switch and disabled feature reject everything, including hits | PASS | `test_ai_tts_http.py::test_http_disabled_feature_is_ai_unavailable_and_submits_nothing`; `test_ai_tts_service.py::test_refused_gate_provider_and_storage_spend_nothing` | none |
| V | Fail closed to AI_UNAVAILABLE manual fallback | PASS | `test_ai_tts_http.py::test_http_provider_failure_falls_back_to_ai_unavailable_not_silence`; `test_ai_tts_service.py::test_unknown_provider_outcome_fails_closed_and_keeps_its_exposure`; `::test_storage_write_failure_falls_back_and_invalidates_the_entry` | none |
| W | Retention at most 30 days from generation; immutable expiry; database refuses extension and deletion | PASS | `test_ai_tts_consent_race.py::test_retention_clock_starts_at_generation_not_at_admission`, `::test_pending_entry_carries_no_retention_instant_before_generation`; `test_ai_tts_service.py::test_database_refuses_expiry_extension_and_deletion_of_audio_rows`; `tests/unit/test_ai_tts_policy.py::test_retention_is_at_most_thirty_days` | none |
| X | Cache hits never extend retention; exact expiry boundary (serve one microsecond before, refuse at the instant) | PASS | `test_ai_tts_service.py::test_generates_once_then_serves_the_cache_without_a_second_submission` (`expires_at` unchanged after a hit); `::test_expiry_is_exact_one_microsecond_before_serves_and_at_the_instant_refuses` | none |
| Y | Hourly durable sweep: idempotent, bounded, retried with backoff, physical deletion, orphan recovery; hourly identity | PASS | `test_ai_tts_service.py::test_sweep_deletes_expired_audio_and_leaves_accounting_untouched`, `::test_failed_deletion_is_retried_with_backoff_until_confirmed`, `::test_orphaned_pending_entry_is_invalidated_and_its_absent_key_is_idempotent`, `::test_sweep_invalidates_audio_whose_source_notification_is_gone`; `tests/integration/test_scheduler_tts_sweep.py::test_tts_sweep_is_an_hourly_recurring_spec`, `::test_materialiser_creates_one_sweep_per_hour_and_never_duplicates` | The 24-hour physical deletion target is shown by the sweep and schedule behaviour, not by a wall-clock run |
| Z | Privacy and accounting: only the approved notification text is sent; deletion never alters accounting; `mokama_app` privileges (see privilege section) | PASS | `test_ai_tts_service.py::test_sweep_deletes_expired_audio_and_leaves_accounting_untouched`; `test_ai_tts_service.py::test_real_adapter_sends_the_approved_request_and_returns_decoded_wav` (payload keys); `test_ai_tts_restricted_runtime.py::test_tts_lifecycle_and_privilege_boundaries_under_mokama_app`; `tests/unit/test_ai_tts_policy.py::test_speakable_text_refuses_bounds_control_characters_and_contact_details` | Privacy evidence covers the notification source only. Job-summary privacy is deferred with job-summary TTS |

Coverage gaps: none demonstrated. Two items remain PARTIAL-by-limitation: D (Odia native review evidence) and the wall-clock deletion target in Y. Neither is a defect in the implementation under the owner's scope.

### Price provisioning (operator script, development only)

- Dry run: `python scripts/provision_ai_price.py --catalogue sarvam-bulbul-v3-tts-payg --verified-on 2026-12-29 --reason "Official Sarvam pricing page reviewed 2026-12-29"` prints `rate_micro_inr=3000000` per 1,000 characters, `effective_from=2026-12-29T00:00:00+05:30`, `expires_at=none`, source `https://docs.sarvam.ai/api/getting-started/pricing`. Nothing written.
- Apply on the scratch development database `mokama_schema_scratch_test` only: `--apply`, typed confirmation `PROVISION` in a pseudo-terminal. Result: `state=provisioned`, one row. The stored row: `rate_micro_inr 3000000`, `currency INR`, `expires_at NULL`, `verified_on 2026-12-29`, `source_url https://docs.sarvam.ai/api/getting-started/pricing`, `created_at` recorded. The schema has no free-text reason column, so provenance is the source URL, verification date and creation time.
- Not applied to `mokama_test`: its price rows are immutable and the `no_price` tests depend on an empty table. Test fixtures provision through the same `provision_catalogue` function. No production provisioning was performed.

### Defects found and fixed in this closure

1. Consent race on the cache-hit path: the TTS quota charge was not released. Fixed in `synthesize_notification`; tests fail without the fix.
2. Admission-anchored expiry (`0014` `ai_tts_expiry_window`): replaced by generation anchoring in `0015`.
3. Retention guard gap: a write to `generated_at` on a row that never had a retention instant was refused only by the CHECK constraint. The guard now refuses it directly.
4. Test-side: the first race injection took the wrong code path, and the Redis counter helper leaked across accounts because Redis is not cleared between tests. Both corrected; the helper is scoped to the account's counter digest.

### Validation

- `make check VENV=/tmp/lockvenv`: exit 0 on the final tree (ruff lint and format, mypy 404 files, cheap checks). Log: `/tmp/make_check_closure2.log`.
- `make docs-check`: 9 of 9 passed, exit 0. Log: `/tmp/docs_check_closure.log`.
- `git diff --check`: exit 0.
- Targeted TTS, race, restricted-role, scheduler, STT restricted-runtime, rolling and STT quota, grants, migrations, auth-schema migration, 0012 drill, and scheduler contracts: 186 passed, exit 0 (before the S3 change). The S3 unit file adds 12 tests, passing in the full run.
- Final-tree full suite: see above.
- Full suite on the final tree (with the S3 change), CI coverage gate (`--cov=app --cov-fail-under=85`): **2,365 passed, 0 failed, exit 0**, coverage **86.71%** (floor 85%), 2,834.86 s. Log: `/tmp/full_suite_closure_final.log`. The earlier closure run on the pre-S3 tree was 2,353 passed, 86.68%.

### Residuals and limitations (recorded, not hidden)

- The platform per-minute limiter sits in front of the AI quota; the hourly quota is verified against the real counter.
- Odia: no native-review record in the repository. Notifications use the existing reviewed catalogue. Job-summary Odia is deferred.
- The S3 private storage backend's `delete_final` is tested with a recording fake client only (`tests/unit/test_storage_s3_delete.py`): it checks the bucket and key sent, the idempotent absent-object case, and that every malformed or foreign key is refused before any client call. It is not run against a real bucket in this sandbox.
- The 24-hour physical-deletion target is not proven by a wall-clock run.
- Job-summary TTS is a mandatory tracked follow-up and is not activated.
- Production price provisioning, production activation, live provider calls and spend are out of scope and have not occurred.

## Batch 19C-3 — voice-assisted employer job drafting (IN PROGRESS, PARTIAL)

Status: **not accepted.** Only the deterministic post-model layer is implemented. Verdict for this checkpoint: `VOICE FLOW PARTIAL`.

Implemented and tested:
- `app/modules/ai/voice_draft.py`: pure checks from Part I I3 ("Backend checks after the model answers"). Strict extraction object (unknown keys rejected); rupees to integer paise via `Decimal` (₹800/day → 80000, ₹100/hour → 10000; fractional paisa refused); no hourly↔daily conversion; contradictory wage bases require review; wage sanity limit; IST reference date from the injected instant (no wall-clock fallback); past and inverted dates flagged and never moved; uncertain start times not made exact; no overnight hourly shifts; headcount above one warns "one_worker_per_job" and stays at one.
- `tests/unit/test_ai_voice_draft.py`: 27 tests, all passing. `ruff`, `ruff format`, and strict `mypy` are clean on both files.

Not yet implemented (blockers for `VOICE FLOW ACCEPTED`):
- The employer job-parse contract still uses the four-field `JobDraft` (trade, city, headcount, hourly rate). Moving it to the I3 schema changes the Sarvam LLM schema and the job-parse regression, so it is not yet done.
- Reference mapping of trade and location to authoritative IDs (`trade_id`, `state_id`, `district_id`, `block_id`) is not implemented. The draft cannot yet be submitted to `POST /jobs` without these.
- The voice-specific draft route, the consent check for STT plus parse, the re-check of authorisation between STT and parse, and the client transcript-to-parse contract are not implemented.
- Sixteen E2E workflows, the ≥20-scenario language dataset, privacy and accounting evidence for the combined flow, and the `mokama_app` restricted-runtime path are not started.
- Documentation (SARVAM_PROVIDER_CONTRACT, API docs, HANDOVER, DECISIONS, PROGRESS) is not updated for 19C-3 beyond this section.
- Expired introductory Sarvam-105B pricing (expires 2027-01-01T00:00:00+05:30) is not addressed. Nothing has been extended and no 2027 rate has been invented. Production price activation is out of scope.
