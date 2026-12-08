> V3: read [Part M](PART_M_v3_contracts.md) alongside this part. It supersedes conflicting legacy wording.

# PART J: SECURITY, PRIVACY AND DATA RULES

> I am not a lawyer. Have a lawyer review the privacy notice, terms, and retention rules before launch.

## J1. Authentication and access checklist
- [ ] OTPs hashed, short-lived, single-use, rate-limited, never logged
- [ ] SMS-pumping protection: bot check, +91 only, per-IP and per-device caps, spend alert
- [ ] Refresh tokens hashed and rotated; reuse revokes the whole family
- [ ] Every request re-checks user status (30-second cache, cleared on change)
- [ ] PIN uses Argon2id with lockout
- [ ] Admin: strong password, TOTP, 30-minute idle timeout, lockout, generic errors
- [ ] No endpoint accessible without an explicit auth dependency (automated test)
- [ ] Object-level access checks on every id in a path (automated test)
- [ ] `TEST_PHONE_NUMBERS` impossible in production (startup check)

## J2. Who can see what

| Field | Self | Other party (booked job) | Other party (before booking) | Admin | Public |
|---|---|---|---|---|---|
| Phone number | Yes | **Yes, only after funding** | No | Masked, audited reveal | No |
| Exact address of job | Yes | Yes after funding | Block level only | Yes | No |
| Date of birth | Yes | No | No | Yes (audited) | No |
| Name | Yes | Yes | Yes | Yes | No |
| Trade, area (block), honour, jobs completed | Yes | Yes | Yes | Yes | No |
| ID/labour documents | Yes | No | No | Yes (audited) | No |
| Payout account | Masked | No | No | Masked | No |
| Photos | Yes | Yes | Profile photo only | Yes | No |

Reason for the phone rule: if numbers are shared before escrow is funded, people take the deal outside the app and the platform loses its protection and its income.

## J3. Privacy and consent (India)
- The DPDP Act rules notified in November 2025 phase in over about 18 months. Sources reviewed in December 2026 said the main duties (notice, consent, children's data, and others) are due from **13 May 2027**. Build for them from the start and **confirm the dates and your obligations with a lawyer**.
- Show a **separate**, plain-language privacy notice in the user's language. Do not bundle it with the terms.
- Record each consent: type, version, language, time, hashed IP.
- **Adults only (18+).** This avoids the extra duties for children's data.
- Collect only what you use. Every field in Part D must have a stated purpose (add a `purpose` comment in the model).
- Users can see, correct, export and delete their data (Prompt 20).
- Do not collect Aadhaar numbers. Get legal advice before any ID verification.
- Location: off by default. If you enable it, store only the check result, never raw coordinates.
- Voice: delete audio right after transcription unless the user agrees otherwise.

## J4. Retention and deletion

| Data | Keep for | Notes |
|---|---|---|
| OTP logs | 30 days | Hashed phone only |
| Abandoned sign-ups (phone verified, nothing else) | 30 days | Then delete |
| AI inputs and outputs | 180 days | Keep aggregate metrics longer |
| Notifications | 12 months | Then delete |
| Profile data of deleted users | Anonymise after 30 days | Keep job and payment records with identity removed |
| Ledger, tranches, provider events, audit log | **As the law requires** | Ask your CA how many years. Never delete early. |
| Dispute records | Same as payments | Evidence files follow the dispute |
| Backups | 30 days rolling | Deleted data disappears from backups on expiry |

Deletion is blocked while money is held or a dispute is open.

## J5. Incident response (summary; full runbook in `docs/RUNBOOKS.md`)
1. Contain: revoke all sessions, rotate secrets, disable affected feature flags.
2. Assess: what data, how many people, since when (audit and access logs).
3. Notify: affected people and the authorities as the law requires, within the legal time limit (confirm with your lawyer).
4. Fix, then write a post-incident report.

## J6. Application security checklist
- [ ] Parameterised queries only (ORM). No string-built SQL.
- [ ] No server-side fetching of user-supplied URLs.
- [ ] File uploads: type allowlist, size cap, random keys, private bucket, metadata stripped.
- [ ] CORS limited to your own origins; security headers set; request size and time limits.
- [ ] Dependencies pinned, `pip-audit` in CI, automatic update PRs.
- [ ] Secrets only in environment or secret manager.
- [ ] Logs never contain OTPs, tokens, full phone numbers or bank details.
- [ ] Webhooks verified by signature on the raw body.
- [ ] All money endpoints idempotent and covered by concurrency tests.
- [ ] Admin actions audited with reasons; maker-checker for large manual payments.
