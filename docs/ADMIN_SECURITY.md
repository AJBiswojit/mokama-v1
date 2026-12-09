# Administrator security and review (Prompt 06)

## Provisioning and keys

Use `python -m scripts.create_super_admin` in a trusted interactive terminal with
an explicit `MIGRATION_DATABASE_URL` available **only** to the operator. Create
two distinct, named super-admins, each with their own privately entered
password. The advisory lock serializes bootstrap and closes it after two
accounts; the operator must independently verify the people are distinct. Do not
pass credentials as command arguments or place them in tickets, logs or replay
records. Each administrator enrolls TOTP before receiving a session. Back up the
single-use codes privately; lost-factor reset remains disabled until there is
an approved secure identity-verification process.

Set `ADMIN_JWT_SECRETS` and `IDENTITY_ENCRYPTION_KEYS` (independent of each other
and of user signing, OTP, application, and storage secrets). The latter is an
ordered comma-separated list of URL-safe base64 keys representing 32 bytes
apiece. New ciphertext uses the first key; keep old keys until dependent rows
have been re-encrypted or retired. The AES-GCM envelope is versioned, and binds
each secret to a purpose and record (or enrollment challenge). Key loss fails
closed. No automatic re-encryption is claimed. Empty admin signing keys disable
admin login. Use synchronized clocks: API authorization uses the shared Clock;
the settings database gate independently uses PostgreSQL statement time.

`--attest-review-identity` records an operator-verified link to an existing
marketplace user or an explicit independently verified `NONE`. No association
is inferred from email. Unattested actors cannot perform marketplace reviews;
a linked actor cannot read/review their own requests. This does not reliably
detect undeclared accounts, relatives, or other affiliations: use independent
operator identity checks and manual recusal.

The offline password corpus is the set of SHA-256 hashes of case-folded entries
at least 12 characters long (483 distinct entries) from SecLists
`Passwords/Common-Credentials/xato-net-10-million-passwords-100000.txt`, pinned
at `913b327317496d062bcc7cace524aaad8a693be2` (SecLists, MIT). It is not a
complete breached-password check; no submitted credential goes to a service.

## API

Routes below are relative to `/api/v1/admin`. No admin endpoint accepts user
access or refresh tokens. All admin responses are non-cacheable. Write clients
must not persist credential-bearing responses in telemetry. Role and live session
authority are read from PostgreSQL, not from a claim or positive cache.

| Route | Caller / boundary |
| --- | --- |
| `POST /auth/login` | Email and password (or one-use provision credential); only a challenge is returned |
| `POST /auth/2fa/setup`, `/auth/2fa/confirm` | Enrollment challenge; provisioned users choose their own password at confirmation |
| `POST /auth/2fa` | Login challenge + TOTP or one backup code |
| `POST /auth/refresh` | Rotating administrator refresh token |
| `GET /auth/sessions`, `DELETE /auth/sessions/{sid}`, `POST /auth/logout`, `/auth/logout-all`, `/auth/reauth` | All roles, own session(s); reauth requires password + unspent TOTP |
| `POST /auth/password/change` | All roles, only own password, recent proof; revokes sessions and challenges |
| `GET /admin-users`, `/admin-users/{target}` | Super-admin |
| `POST /admin-users`, `PATCH /admin-users/{target}`, `POST /admin-users/{target}/disable`, `/enable` | Recent super-admin; initial API provision is support only; no self-mutation of authority |
| `POST /admin-users/{target}/role-grants` and `POST /admin-users/{target}/role-grants/{approval_id}/{approve,reject,execute}` | Recent super-admin; immutable, expiring typed grant with independent maker/checker, no prohibited self-authority; no generic executor |
| `GET /{queue}`, `/{queue}/{target}`, `/{queue}/{target}/evidence/{evidence_id}/url` | Moderator or super-admin for `approvals`, `verification-documents`, `profile-change-requests`; super-admin for `phone-recoveries`; explicit reviewer attestation |
| `POST /{queue}/{target}/{approve,reject}` | Same queue authority and attestation; recovery also requires recent proof; reason and `Idempotency-Key` required |
| `GET /settings`, `PUT /settings/{key}` | Super-admin; PUT requires recent proof, reason and `Idempotency-Key` |

Five failed account attempts lock for 15 minutes. Challenges last at most five
minutes and have at most five attempts. TOTP accepts ±1 step and stores the
actual accepted step, so it cannot be reused across requests. Access expires
in 15 minutes; idle timeout is 30 minutes; session families have a fixed 30-day
end. Refresh rotates and replay revokes its family. Refresh cannot refresh
proof for privileged writes: reauthenticate with password and TOTP, valid for
strictly less than five minutes and scoped to that session.

Queue filters support role (where applicable), age and risk flags; paging
binds cursors to the caller and filters. `overdue` is computed against the
injected clock; `repository.overdue_approvals` is the SQL query for Prompt 18.
Review decisions use persisted proposals and recheck evidence/role/eligibility
and applicable consent. Rejected candidate roles do not remove an independently
active role. Scoped private evidence links expire after 60 seconds, after audit
commit. A previously issued signed link cannot be immediately revoked. Local
storage, synthetic notices and test scanner rows demonstrate control flow only.

## Operational restrictions

- No public recovery mutation or generic approval executor. Lost-phone review
  can record an independent synthetic decision and a non-secret old-phone
  notice intent. Only the guarded internal finalizer can apply recovery; it
  requires bound verified target and old identity, independent immutable
  authorization, and confirmed delivery to the old identity plus cooldown.
  Provider acceptance and outbox publication are not delivery. Production
  remains disabled until reviewed evidence rules and Prompt 07 durable delivery
  proof exist. The synthetic finalizer test is not provider verification.
- `REQUEST_TTL_SECONDS` (integer 60–604800) is the only HTTP-editable setting.
  The settings registry remains authoritative. The database function has an
  explicit allowlist, current-session check, hardened search path, append-only
  audit write and dedicated non-login owner; direct runtime settings DML is
  denied. Redis cache invalidation happens after commit. Env/provider readiness,
  funding and payment modes are not mutable here.
- Retain and monitor protected audit records; do not log passwords, codes,
  tokens, full phone numbers, evidence links/storage keys or explanations.
  Standard decision outbox entries carry scoped IDs, state, role and language,
  not confidential evidence. No Prompt 07 delivery or Prompt 09 scheduling is
  implemented here. Keep migration credentials out of the API environment.

### Final merge-gate clarifications

The last-usable-super-admin guard treats a candidate as usable only while active
and not currently locked out, with non-bootstrap Argon2id credential material,
completed MFA, and a context-valid TOTP secret readable with the configured
keyring. This is a structural check under the existing serialized account
change; it cannot prove that the independent operator still possesses their
password and authenticator. No API action reopens installation bootstrap.

The settings function derives audit attribution from a live, recently verified
session row, not an HTTP body or a caller-supplied actor ID. `mokama_app` is a
trusted backend identity, not the identity of a human or a boundary against a
compromised application/database credential. Keep it private; the API remains
responsible for bearer/RBAC enforcement. Local and CI coverage both use
`source = ["app"]`, `branch = true`, and `concurrency = ["thread", "greenlet"]`
with the unchanged 85% floor and exclusions. Coverage reported before enabling
SQLAlchemy greenlet tracing is not directly comparable with current coverage.
