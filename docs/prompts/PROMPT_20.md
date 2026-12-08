<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_J_security_privacy.md`

---

## PROMPT 20: Privacy, consent enforcement, data lifecycle
**Depends on:** 19. **Read:** Part J3-J5, Part D1 (consents, data_requests).

```text
TASK: Build data protection features.

BUILD
1. Consent enforcement: require current versions of privacy_notice and terms for every active user; when a new version is published (settings), returning users must re-consent before using write endpoints (return CONSENT_REQUIRED). Notices are separate records, available in en/hi/or, with the language recorded.
2. Data requests: POST /me/data-requests for export, correct, delete. Export builds a JSON/ZIP of the user's data (profile, jobs, requests, payments summary, honour events, notifications, consents) delivered through a short-lived download link and a notification. Delete follows J4: blocked while any tranche is not settled or any dispute is open; otherwise soft-delete, revoke sessions, anonymise personal fields after the grace period, retain financial and audit records as required (J4).
3. Retention jobs (RETENTION_JOBS, daily): purge otp_events after 30 days; AI inputs/outputs older than 180 days (keep aggregated metrics); abandoned phone_verified accounts with no profile after 30 days; expired idempotency keys and outbox rows; anonymise deleted users after 30 days; remove orphan files. Every retention action is counted and logged.
4. Field-level safeguards: ensure phone numbers appear in API responses only where J2 allows; mask in admin lists (last 4 digits) with an audited "reveal" action.
5. Breach-response runbook in docs/RUNBOOKS.md (who is notified, what is logged, how to revoke all sessions and rotate secrets).
6. Privacy tests: a test that scans all response schemas for fields named phone, dob, address, bank, upi and fails unless the field is on an allowlist; a test that deleted users cannot log in; export contains no other users' data.

TESTS: consent gating, export completeness and isolation, deletion blockers, anonymisation correctness, retention counts, admin reveal is audited.
```


## V3 mandatory acceptance criteria
M7 data rights, retention and restricted existing-obligation access. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
