<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_G_api.md`
- `docs/guide/PART_J_security_privacy.md`

---

## PROMPT 05: Profiles, files, consents, review submission
**Depends on:** 04. **Read:** Part D1, Part E1, E10, Part G2, Part J.

```text
TASK: Build profiles, file uploads, consents, verification documents, and the submit-for-review flow.

BUILD
1. Worker and employer profile services and endpoints (G2). Validation: name 2-80 chars, date of birth must prove age >= 18 (reject otherwise with a clear code AGE_NOT_ELIGIBLE and do NOT store the date), up to 3 trades, location must be a valid state/district/block chain, pincode 6 digits.
2. profile_completeness calculation (documented in code and tested).
3. Files: POST /me/files/presign returns a presigned upload to private object storage. Enforce content type allowlist (jpeg, png, webp, pdf), max size from MAX_UPLOAD_MB, random storage keys. POST /complete verifies size and sha256, strips image metadata, marks scanned_status (hook for an antivirus scanner; default "skipped" in dev). Downloads only through short-lived presigned URLs, only for the owner or an admin with permission (audit-log every admin view of a document). Put storage behind an interface with two adapters: S3Storage (production; MinIO in Docker dev) and LocalFilesystemStorage (used when S3_ENDPOINT is unset, in tests, and in sandboxes without Docker; presigned URLs become short-lived signed URLs served by a dev-only route). Tests use LocalFilesystemStorage.
4. Consents: record notice version, language, timestamp, hashed IP. Required before submit: privacy_notice and terms. Support withdrawal. Consent notices must be separate records, never bundled (Part J3).
5. Verification documents (labour card, e-Shram, GST, other). NEVER accept or store Aadhaar numbers: reject uploads or fields typed aadhaar and document this in the API errors.
6. POST /me/submit-for-review: checks E10 required fields, then runs auto-pass rules (E1). Pass -> role_status active and user status active. Otherwise -> under_review, create the admin approval record, schedule APPROVAL_QUEUE_SLA_20H and _24H timers.
7. Public limited profile endpoints: worker view shows name, trades, area, honour, jobs completed, verification badges; NEVER phone, DOB, exact address. Phone numbers are shared only between a worker and employer of a BOOKED job (Part F / Prompt 10 rule).
8. Risk flags: create a risk_flag when the same document hash is used by two users, or when an account is submitted with a duplicate name + DOB + block combination.
9. Users can edit allowed profile fields after approval. Name and DOB changes after approval go through admin review (create a pending change record).

TESTS: under-18 rejection stores nothing, location chain validation, upload rules, storage contract suite with local adapter in sandbox, MinIO in CI/staging, download authorisation, submit-for-review paths (auto-pass, queue), consent withdrawal, duplicate-document flag, public profile never leaks private fields.
```


## V3 mandatory acceptance criteria
Adult verification both roles, quarantine, review records and role independence per M2/M7. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
