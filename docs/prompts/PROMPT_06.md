<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_G_api.md`
- `docs/guide/PART_J_security_privacy.md`

---

## PROMPT 06: Admin authentication, roles, approvals, audit log, settings
**Depends on:** 05. **Read:** Part D1 (admin tables), Part G1, G8, Part J2.

```text
TASK: Build the admin side foundation.

BUILD
1. Admin login: email + password (Argon2id), then a second step with TOTP (pyotp) or a one-time backup code. Same error message for every failure. Lock after 5 failures for 15 minutes. Admin sessions: access token 15 min, idle timeout 30 min, refresh rotation like users.
2. Endpoints for 2FA setup/confirm, password change (min 12 chars, check against a common-password list), forced 2FA enrolment on first login.
3. Role-based access: super_admin, moderator, support. Implement a require_role(...) dependency and a permission matrix test that walks every /admin route and asserts which roles may call it (use the table in G8).
4. scripts/create_super_admin.py (interactive, never takes password from command line arguments).
5. Audit log service: write_audit(actor, action, entity, before, after, reason). Reason is mandatory for approve/reject/suspend/delete/honour-adjust/manual payment/setting change. Used by every admin endpoint through a decorator or service call.
6. Approvals queue: list with filters (role, age of submission, flags), detail with documents (audited access), approve, reject (reason code + free text). Notify the user with the right language (Prompt 07 will plug in; for now emit an outbox event).
7. Admin users CRUD (super_admin only), disable/enable.
8. Settings endpoints: GET all, PUT one key with type and range validation, audit log entry with before/after, cache bust.
9. Seed an "approval SLA overdue" query that Prompt 18 will use for the dashboard.

TESTS: login flows, lockout, TOTP drift window, backup code single use, permission matrix, audit entries exist for every mutating admin action, settings validation (cannot set request TTL to 0, etc.), admin cannot approve their own account.
```


## V3 mandatory acceptance criteria
Separate admin audience, approval records and secure audit; implement maker/checker foundation. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
