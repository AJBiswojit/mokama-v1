# Attendance finding evidence mapping (Prompt 19, Part A)

Status key: **PASS** = executed and passing on the committed tree; **PARTIAL** = some
behaviour executed, a stated part not yet executed; **FAIL** = executed and failing;
**BLOCKED** = cannot be executed with the supported surface.

**Source caveat.** The "18 previously authorized attendance evidence requirements" are
not held in this repository (`PROMPT_19.md` is the AI prompt; attendance rules appear only
as summaries in DECISIONS and PROGRESS). Rather than reconstruct a list of 18, this table
maps the requirements as enumerated in the Prompt 19 Part A and post-cancellation
instructions. The owner should supply the 18-item list so it can be mapped one-to-one.

Test files: `HTTP` = `tests/integration/test_work_attendance_http.py`;
`FIND` = `test_work_hourly_attendance_finding.py`;
`ESC` = `test_work_attendance_escrow_evidence.py`;
`REC` = `test_work_attendance_record_only_conservation.py`.

| # | Requirement | Executed test(s) | Status |
|---|---|---|---|
| 1 | Authenticated HTTP propose, approve, reject, execute | HTTP `test_maker_checker_flow_over_http_with_replay_and_privacy` | PASS |
| 2 | Authorized reads (GET findings) | HTTP maker-checker flow (read asserted) | PASS |
| 3 | Explicit permission; unauthenticated and unauthorized refused | HTTP `test_unauthenticated_and_unauthorized_requests_are_refused` | PASS |
| 4 | Maker ≠ checker | FIND `test_maker_cannot_check_own_proposal`; HTTP flow | PASS |
| 5 | Active super-admin checker required | FIND `test_non_super_admin_cannot_check` | PARTIAL (a disabled super-admin checker is not tested) |
| 6 | Party and linked-admin COI exclusion | HTTP `test_linked_admin_and_party_conflicts_are_refused` | PASS |
| 7 | Recent TOTP at HTTP boundary | HTTP `test_unauthenticated…` (no recent TOTP → `recent_totp_required`) | PARTIAL (window expiry not tested; absence is) |
| 8 | Stale-TOTP rejection | HTTP `test_unauthenticated…` (absent recent TOTP only) | PARTIAL |
| 9 | Reauthorization inside the mutation transaction | HTTP `test_session_revoked_between_authorization_and_transaction_writes_nothing` | PASS |
| 10 | Revocation race: zero findings, financial mutations, execution records on failure | HTTP revocation race test (snapshot before and after) | PASS |
| 11 | Material evidence and financial-fact binding; stale material refused | FIND `test_stale_proposal_is_refused_after_material_change` | PASS |
| 12 | Idempotent execution and replay | HTTP replay; ESC `test_replayed_decision_and_proposal_cannot_double_protect` | PASS |
| 13 | Append-only audit (finalized rows immutable) | Trigger defined in `0012`; no test in this set asserts UPDATE/DELETE rejection | PARTIAL |
| 14 | Privacy-safe projections | HTTP maker-checker flow (privacy assertions) | PASS |
| 15 | Standard error envelope | HTTP refusal tests assert `error.details.reason` | PASS |
| 16 | Authenticated ASGI tests | HTTP file (`create_app`, real token, `AdminSession`) | PASS |
| 17 | Genuine occurrence, correct session and assignment | FIND/ESC cancellation fixtures; no-occurrence refusal in code | PARTIAL (wrong-assignment refusal not tested) |
| 18 | Qualifying attendance before cancellation | FIND `test_qualifying_finding_satisfies_the_arrival_gate` | PASS |
| 19 | Qualifying attendance exactly at cancellation | Not asserted at the exact boundary | PARTIAL |
| 20 | Later attendance refused | FIND `test_arrival_after_cancellation_is_refused` | PASS |
| 21 | Generic dispute outcomes insufficient | Not executed in this set | PARTIAL |
| 22 | Negative finding: no adverse consequence, no money | FIND `test_negative_finding_changes_no_money_and_no_penalty`; ESC `test_negative_finding_leaves_the_settlement_unchanged_with_no_adverse_effect` | PASS |
| 23 | Worker-only clock-in insufficient | ESC `test_worker_only_clock_in_never_raises_the_guarantee` | PASS |
| 24 | Employer refusal does not block authorized adjudication | Not explicitly executed | PARTIAL |
| 25 | Legitimate trusted-arrival paths still valid (employer confirm, admin confirm, in-radius arrival) | Existing hourly suites cover arrival; no targeted re-run in this set | PARTIAL |
| 26 | Settled money never reversed by a late finding | ESC `test_settled_money_is_never_reversed_by_a_late_finding` | PASS |
| 27 | Rejected or expired proposal does not block a fresh one | FIND `test_rejected_proposal_does_not_block_a_fresh_one` | PASS (expiry path not separately tested) |
| 28 | Escrow scenarios A/B/C: 10 000→20 000, 20 000→20 000, 30 000→30 000 | ESC `test_finding_raises_unconfirmed_guarantee_to_fifty_percent_through_settlement` and sibling cases | PASS |
| 29 | RECORD_ONLY conservation: gross 30 000, incremental supplements, `agreed = confirmed + balance + waived` | REC `test_raised_protection_and_later_earnings_reconcile_without_duplication` | PASS |
| 30 | Finding creates no Honour effect or adverse record | REC `test_finding_does_not_touch_honour_or_create_adverse_records` | PASS |
| 31 | Existing waivers respected and not silently reversed | No supported waiver-writing path outside dispute adjudication | BLOCKED |

## Summary (rows 1–31)

PASS 19 · PARTIAL 11 · BLOCKED 1 · FAIL 0.

Gaps to close before this table is complete: disabled-checker refusal (5); TOTP expiry
window (7–8); append-only trigger rejection test (13); wrong-assignment refusal (17);
exact-boundary attendance (19); generic dispute outcome insufficiency (21); employer-refusal
path (24); targeted trusted-arrival regression (25); expiry path (27). Row 31 needs an owner
decision on whether dispute-adjudicated waivers should be exercised through the existing
dispute service, since no direct waiver path exists.
