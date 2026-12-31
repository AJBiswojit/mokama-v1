# Attendance finding evidence mapping (Prompt 19, Part A)

Status key: **PASS** executed and passing on the committed tree; **PARTIAL** part executed, a
stated part not yet executed; **FAIL** executed and failing; **BLOCKED** cannot be executed
with the supported surface; **NOT RUN** not executed in this closure.

Node IDs are exact pytest collection IDs (collected 2026-12-29 on `f5575d7`). Paths are
relative to the repository root.

Files: `GAP` = `tests/integration/test_work_attendance_gap_closure.py`; `HTTP` = `tests/integration/test_work_attendance_http.py`; `WAV` = `tests/integration/test_work_attendance_waiver.py`;
`ESC` = `tests/integration/test_work_attendance_escrow_evidence.py`; `REC` = `tests/integration/test_work_attendance_record_only_conservation.py`; `FIND` = `tests/integration/test_work_hourly_attendance_finding.py`.

**Source caveat.** The owner's original 18-item list is cross-referenced in Part 2 below. The
expanded 31-row table in Part 1 is retained and not weakened.

## Defects found and fixed during closure

| Defect | Evidence before fix | Fix | Regression test |
|---|---|---|---|
| D1: a generic FAVOUR_WORKER dispute decision established trusted arrival, because the hourly gate matched any admin or employer CLOCKED_IN event | `test_g` failed (`_arrived` returned True) | Gate uses the explicit `clock_in_confirmed_by/_at` employer or admin confirmation, as WorkDay does (`cancellation.py`) | `GAP::test_g_favour_worker_decision_cannot_establish_qualifying_attendance` |
| D2: the restricted runtime role could INSERT a finding citing a **pending** approval, which the arrival gate would honour | `test_k` failed ("a finding citing a pending approval was accepted") | BEFORE INSERT provenance trigger in migration 0012 (unmerged): executed approval, same operation, session, assignment, maker and checker, active super-admin checker. The service consumes the approval before inserting the finding | `GAP::test_k_runtime_insert_cannot_make_an_unapproved_finding_effective` |
| S1 (supersession): `test_escrow_lifecycle.py::test_hourly_checkout_uses_one_funded_cap` treated a bare employer-actor event as confirmation. No service writes that shape | Failed after D1 fix | The test now asserts the bare event is insufficient, then uses the service's `clock_in_confirmed_by` representation | `test_escrow_lifecycle.py::test_hourly_checkout_uses_one_funded_cap` |

## Part 1. Expanded 31-row mapping

| # | Requirement | Executed test node(s) | Assertions relied on | Status |
|---|---|---|---|---|
| 1 | Authenticated HTTP propose, approve, reject, execute | `tests/integration/test_work_attendance_http.py::test_maker_checker_flow_over_http_with_replay_and_privacy` | 200 responses, state transitions, one finding | PASS |
| 2 | Authorized reads | same test | GET findings projection | PASS |
| 3 | Explicit permission; unauthenticated and unauthorized refused | `tests/integration/test_work_attendance_http.py::test_unauthenticated_and_unauthorized_requests_are_refused` | 401 anonymous; 403 support role; no writes | PASS |
| 4 | Maker ≠ checker | `tests/integration/test_work_hourly_attendance_finding.py::test_maker_cannot_check_own_proposal`; HTTP maker flow | Forbidden; no finding | PASS |
| 5 | Active super-admin checker | `tests/integration/test_work_attendance_gap_closure.py::test_a_disabled_checker_is_refused_and_pending_proposal_stays_pending`; `tests/integration/test_work_hourly_attendance_finding.py::test_non_super_admin_cannot_check` | Disabled checker Forbidden; approval stays `pending`; disabled maker cannot propose | PASS |
| 6 | Party and linked-admin COI | `tests/integration/test_work_attendance_http.py::test_linked_admin_and_party_conflicts_are_refused` | COI refusal on `linked_user_id` and party | PASS |
| 7 | Recent TOTP at HTTP boundary | `tests/integration/test_work_attendance_http.py::test_b_recent_totp_boundary_is_exact_at_the_http_boundary`; unauthenticated test | `recent_totp_required` at absent and exactly-5-minute TOTP | PASS |
| 8 | Stale TOTP rejection | same B test | Exactly five minutes old: 403; one second fresher: 200 | PASS |
| 9 | Reauthorization inside the mutation transaction | `tests/integration/test_work_attendance_http.py::test_session_revoked_between_authorization_and_transaction_writes_nothing` | Revocation between authorization and write | PASS |
| 10 | Revocation race: zero findings, financial mutations, execution records | same test | Snapshot before and after equal | PASS |
| 11 | Changed material evidence invalidates approval | `tests/integration/test_work_hourly_attendance_finding.py::test_stale_proposal_is_refused_after_material_change` | Stale `material_digest` refused | PASS |
| 12 | Replay: no duplicate economic effect | `tests/integration/test_work_attendance_escrow_evidence.py::test_replayed_decision_and_proposal_cannot_double_protect`; HTTP replay | Protected amount unchanged on replay | PASS |
| 13 | Append-only audit (finalized rows immutable) | `tests/integration/test_work_attendance_gap_closure.py::test_c_d_update_and_delete_refused_for_runtime_and_by_trigger` | Runtime UPDATE/DELETE SQLSTATE 42501; owner UPDATE/DELETE SQLSTATE 55000 from trigger; row count 1 | PASS |
| 14 | Privacy-safe projections | `tests/integration/test_work_attendance_http.py::test_maker_checker_flow_over_http_with_replay_and_privacy` | Projection keys only | PASS |
| 15 | Standard error envelope | `tests/integration/test_work_attendance_http.py` refusal tests | `error.details.reason` | PASS |
| 16 | Authenticated ASGI tests | `tests/integration/test_work_attendance_http.py` (whole file) | real access token, `AdminSession`, `create_app` | PASS |
| 17 | Genuine occurrence, session and assignment binding | `tests/integration/test_work_attendance_gap_closure.py::test_e_wrong_session_dispute_or_nonexistent_refused`; `tests/integration/test_work_attendance_dispute_binding.py` (cross-session and nonexistent dispute → Conflict `dispute_not_for_session`, zero findings) | No-cancellation-occurrence Conflict; nonexistent session NotFound; assignment derived from session, never supplied; mismatched or nonexistent `dispute_id` refused | PASS |
| 18 | Qualifying attendance before cancellation | `tests/integration/test_work_hourly_attendance_finding.py::test_qualifying_finding_satisfies_the_arrival_gate`; ESC A/B/C | `_arrived` True | PASS |
| 19 | Qualifying attendance exactly at cancellation | `tests/integration/test_work_attendance_gap_closure.py::test_f_qualifying_attendance_exactly_at_cancellation_establishes_arrival` | `qualifying_arrival_at == CANCEL_AT` and `_arrived` True | PASS |
| 20 | Later attendance refused | `tests/integration/test_work_hourly_attendance_finding.py::test_arrival_after_cancellation_is_refused` | Refused | PASS |
| 21 | Generic dispute outcomes insufficient | `tests/integration/test_work_attendance_gap_closure.py::test_g_favour_worker_decision_cannot_establish_qualifying_attendance` | No finding; `_arrived` False after FAVOUR_WORKER | PASS |
| 22 | Negative finding: no money, no penalty, no adverse consequence | `tests/integration/test_work_hourly_attendance_finding.py::test_negative_finding_changes_no_money_and_no_penalty`; `tests/integration/test_work_attendance_escrow_evidence.py::test_negative_finding_leaves_the_settlement_unchanged_with_no_adverse_effect` | Records unchanged | PASS |
| 23 | Worker-only clock-in insufficient | `tests/integration/test_work_attendance_escrow_evidence.py::test_worker_only_clock_in_never_raises_the_guarantee`; `tests/integration/test_work_attendance_gap_closure.py::test_i_trusted_arrival_regressions_hold_and_self_report_stays_insufficient` | `_arrived` False | PASS |
| 24 | Employer refusal does not prevent dispute access | `tests/integration/test_work_attendance_gap_closure.py::test_h_employer_refusal_does_not_block_the_worker_dispute_path` | Dispute row exists; no finding | PASS |
| 25 | Trusted-arrival regressions | `tests/integration/test_work_attendance_gap_closure.py::test_i_trusted_arrival_regressions_hold_and_self_report_stays_insufficient` (employer-confirmed, admin-confirmed, in-radius True; out-of-radius and clock-in-only False); `tests/integration/test_work_hourly_attendance_finding.py::test_qualifying_finding_satisfies_the_arrival_gate` (explicit finding); `hourly_cancellation_policy::test_on_the_way_alone_is_not_a_trusted_arrival` | As listed | PASS |
| 26 | Settled money never reversed by a late finding | `tests/integration/test_work_attendance_escrow_evidence.py::test_settled_money_is_never_reversed_by_a_late_finding` | Settled records unchanged | PASS |
| 27 | Rejected, expired or stale proposal does not block a fresh one | `tests/integration/test_work_hourly_attendance_finding.py::test_rejected_proposal_does_not_block_a_fresh_one`; `tests/integration/test_work_attendance_gap_closure.py::test_j_expired_proposal_does_not_block_a_fresh_one` | Expired (30-min TTL) stale decision refused with Conflict; fresh proposal executes | PASS |
| 28 | ESCROW scenarios A/B/C | `tests/integration/test_work_attendance_escrow_evidence.py::test_finding_raises_unconfirmed_guarantee_to_fifty_percent_through_settlement[60-20000-20000]`, `[120-20000-20000]`, `[180-30000-10000]` | Protected 20 000 / 20 000 / 30 000 | PASS |
| 29 | RECORD_ONLY conservation (gross 30 000; `agreed = confirmed + balance + waived`) | `tests/integration/test_work_attendance_record_only_conservation.py::test_raised_protection_and_later_earnings_reconcile_without_duplication`; `tests/integration/test_work_hourly_attendance_finding.py::test_qualifying_finding_protects_guarantee_once_for_record_only` | Gross 30 000; identity per record; no ESCROW ops | PASS |
| 30 | No Honour effect from a finding | `tests/integration/test_work_attendance_record_only_conservation.py::test_finding_does_not_touch_honour_or_create_adverse_records` | Honour rows unchanged | PASS |
| 31 | Existing lawful waivers respected, never silently reversed | SERVICE-GENERATED: `tests/integration/test_work_attendance_waiver.py::test_service_waiver_is_structurally_zero_and_finding_adds_only_supplement`. DATABASE-FIXTURE (supplemental identity): `tests/integration/test_work_attendance_waiver.py::test_fixture_existing_waiver_is_preserved_once_through_a_qualifying_finding` | Service: waiver 0 at each step, gross 20 000 after finding. Fixture: waived 10 000 preserved, not confirmed, not deducted twice, no duplicate supplement | PASS (see Part 3 for reachability) |
| 32 | Concurrent checker decisions yield one finding | `tests/integration/test_work_attendance_gap_closure.py::test_11_concurrent_checker_decisions_execute_exactly_one_finding` | One success; one Conflict or Forbidden; one finding | PASS |
| 33 | Mandatory audit or financial failure rolls back everything | `tests/integration/test_work_attendance_gap_closure.py::test_17_mandatory_audit_or_financial_failure_rolls_back_everything` | Injected failures: zero findings, approval state unchanged, records unchanged | PASS |

Row 32 and 33 are the concurrency and rollback requirements, numbered after the 31 expanded rows.

## Part 2. Original 18-item cross-reference

| Orig | Requirement | Executed node(s) | Status |
|---|---|---|---|
| 01 | Qualifying attendance before cancellation | `tests/integration/test_work_hourly_attendance_finding.py::test_qualifying_finding_satisfies_the_arrival_gate`; ESC A/B/C | PASS |
| 02 | Attendance exactly at cancellation | `tests/integration/test_work_attendance_gap_closure.py::test_f_qualifying_attendance_exactly_at_cancellation_establishes_arrival` | PASS |
| 03 | Attendance after cancellation rejected | `tests/integration/test_work_hourly_attendance_finding.py::test_arrival_after_cancellation_is_refused` | PASS |
| 04 | Worker self-report alone insufficient | `tests/integration/test_work_attendance_escrow_evidence.py::test_worker_only_clock_in_never_raises_the_guarantee`; `tests/integration/test_work_attendance_gap_closure.py::test_i_…`; `hourly_cancellation_policy::test_on_the_way_alone_is_not_a_trusted_arrival` | PASS |
| 05 | Generic FAVOUR_WORKER decision insufficient | `tests/integration/test_work_attendance_gap_closure.py::test_g_favour_worker_decision_cannot_establish_qualifying_attendance` (fixed defect D1) | PASS |
| 06 | Employer refusal does not prevent dispute access | `tests/integration/test_work_attendance_gap_closure.py::test_h_employer_refusal_does_not_block_the_worker_dispute_path` | PASS |
| 07 | Maker self-approval denied | `tests/integration/test_work_hourly_attendance_finding.py::test_maker_cannot_check_own_proposal`; HTTP maker flow | PASS |
| 08 | Conflicted admin denied | `tests/integration/test_work_attendance_http.py::test_linked_admin_and_party_conflicts_are_refused` | PASS |
| 09 | Stale TOTP and revoked session denied | `tests/integration/test_work_attendance_http.py::test_b_recent_totp_boundary_…`; `tests/integration/test_work_attendance_http.py::test_session_revoked_…` | PASS |
| 10 | Changed material evidence invalidates approval | `tests/integration/test_work_hourly_attendance_finding.py::test_stale_proposal_is_refused_after_material_change` | PASS |
| 11 | Concurrent decision execution yields one finding | `tests/integration/test_work_attendance_gap_closure.py::test_11_concurrent_checker_decisions_execute_exactly_one_finding` | PASS |
| 12 | Replay produces no duplicate economic effect | `tests/integration/test_work_attendance_escrow_evidence.py::test_replayed_decision_and_proposal_cannot_double_protect` | PASS |
| 13 | ESCROW protected guarantee settlement | `tests/integration/test_work_attendance_escrow_evidence.py::test_finding_raises_unconfirmed_guarantee_…` (3 cases) | PASS |
| 14 | RECORD_ONLY protected obligation settlement | `tests/integration/test_work_attendance_record_only_conservation.py::test_raised_protection_…`; `tests/integration/test_work_hourly_attendance_finding.py::test_qualifying_finding_protects_guarantee_once_for_record_only` | PASS |
| 15 | Previously settled money remains untouched | `tests/integration/test_work_attendance_escrow_evidence.py::test_settled_money_is_never_reversed_by_a_late_finding` | PASS |
| 16 | Restricted `mokama_app` lifecycle and denied mutation | Denied mutation: `tests/integration/test_work_attendance_gap_closure.py::test_c_d_…` (runtime UPDATE/DELETE 42501) and `tests/integration/test_work_attendance_gap_closure.py::test_k_…` (runtime INSERT refused). Lifecycle: attendance propose and decide have **not** been executed under `mokama_app` | PARTIAL: lifecycle not executed under the restricted role |
| 17 | Rollback on mandatory audit or financial persistence failure | `tests/integration/test_work_attendance_gap_closure.py::test_17_mandatory_audit_or_financial_failure_rolls_back_everything` | PASS |
| 18 | Migration upgrade, drift and guarded downgrade | Executed in this closure on the test database: `downgrade 0011`, `upgrade head` with the provenance trigger, `alembic check` reports no new operations. **Not yet executed:** guarded downgrade refusal with a populated findings table; fresh 0011→0012 install on an empty database in this session | PARTIAL: final migration drill pending in the Part C gate |

## Part 3. Waiver reachability (requirement 31)

**Structural result (service-generated, proven by execution).** For every service-created
RECORD_ONLY obligation, the adjudicable slice is `agreed − max(earned, applicable guarantee)`,
and services always create `agreed = protected`. The dispute service therefore waives exactly
0 on the primary (unconfirmed guarantee 10 000, earned 0). After a qualifying finding the
supplement brings gross to the protected 20 000; a second dispute waives 0 on the supplement.
So a positive waiver is **not reachable** through the attendance sequence, and the zero result
is the binding financial outcome. No financially impossible scenario was created to mark a row
PASS.

**Supplemental identity evidence (database fixture, not service-generated).** A positive
waiver can exist only in a state the services do not produce by this route (agreed above
protected). `tests/integration/test_work_attendance_waiver.py::test_fixture_existing_waiver_is_preserved_once_through_a_qualifying_finding`
inserts that state directly, as the Prompt 17 evidence does, and proves identity preservation.
It does **not** prove that the state is reachable.

## Remaining gaps

- Row 16 lifecycle under `mokama_app` and Part 2 row 18 (guarded downgrade with populated rows,
  fresh install) are PARTIAL until the Part C migration and privilege drill runs on the final tree.
- Row 17 mismatched `dispute_id` refusal has no executed test.
- Row 31 positive waiver is structurally unreachable through services; the fixture evidence is
  supplemental only. No owner decision is needed unless a waiver path outside services is intended.

## Summary

Part 1 (33 rows, including rows 32 and 33 for concurrency and rollback): PASS 32 · PARTIAL 1 (row 17) · FAIL 0 · BLOCKED 0 · NOT RUN 0.
Part 2 (18 original items): PASS 16 · PARTIAL 2 (items 16 and 18) · FAIL 0 · BLOCKED 0 · NOT RUN 0.
