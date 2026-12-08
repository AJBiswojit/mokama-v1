<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_A_read_first.md`
- `docs/guide/PART_C_architecture.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_G_api.md`
- `docs/guide/PART_J_security_privacy.md`

---

## PROMPT 04: Authentication (workers and employers)
**Depends on:** 03. **Read:** Part A3 (D4-D6), Part C4, Part D1, Part G1, Part J1.

```text
TASK: Implement phone-number OTP authentication, sessions, PIN login, and phone change.

BUILD
1. OTP (modules/auth/otp.py):
   - 6-digit code from secrets. Store only HMAC(code, OTP_HMAC_SECRET + phone + purpose) in Redis with TTL 300 s. Never store or return the plain code.
   - Max 5 wrong attempts per code, then the code is dead. Resend cooldown 45 s. Caps: 5 sends/hour/phone, 20/hour/IP, 200/day/device label. All values from settings.
   - Purposes: login, register, pin_reset, phone_change_old, phone_change_new.
   - Same response whether or not the phone is registered (no account enumeration).
   - Allow only +91 numbers matching ^[6-9]\d{9}$ after normalisation to E.164.
2. Delivery chain (interface OtpSender): console (dev), fake (tests), real adapter stub for an SMS provider with DLT sender id and template id, WhatsApp adapter stub, voice-call adapter stub. Fallback order SMS -> WhatsApp -> voice after failure or on user request after the second resend. Log to otp_events (hashed phone, no code).
3. Captcha: interface CaptchaVerifier with Turnstile-style adapter and a fake. Required on /auth/otp/send when CAPTCHA is enabled in settings.
4. First successful verify creates the user (status phone_verified), user_roles row for role_intent (worker or employer), an empty profile row, and a consent placeholder. An existing user just logs in. A phone number belongs to one user from its first verify.
5. Tokens: access JWT (15 min, kid header, signing key rotation from JWT_SECRETS). Refresh token = random 256-bit, stored only as SHA-256 hash in auth_sessions, rotated on every use. Reuse of an already-rotated refresh token revokes the whole family (family_id) and returns an error that tells the client to log in again.
6. Logout revokes the session on the server. logout-all revokes all. Sessions list and revoke endpoints.
7. Auth dependency get_current_user: verifies JWT, loads user status (Redis cache 30 s, invalidated on any status change), rejects suspended/deleted users on the very next request, attaches roles.
8. PIN: set (needs a login less than 10 minutes old), login by phone + PIN, Argon2id, lock for 15 min after 5 failures then require OTP, reset after OTP.
9. Phone change: start (needs PIN or fresh OTP), OTP to old number (skip if user marks "I lost it": then create an admin review ticket and delay 24 h before applying), OTP to new number, update, revoke all other sessions, notify old number by SMS.
10. Optional email add and verify (link or OTP). Email is never used to log in.
11. TEST_PHONE_NUMBERS (dev/test only) get a fixed OTP "123456" and never call a provider.

SECURITY: constant-time comparisons, no OTP in logs/responses, generic errors, rate limits on every public endpoint, request body size limits.

TESTS: expiry, single use, attempt cap, cooldown, hourly caps, fallback order (fake senders), enumeration safety (same body and similar timing for known/unknown phone), refresh rotation, reuse detection revokes family, logout really ends the session, suspended user blocked immediately, PIN lock, phone change paths, prod refuses TEST_PHONE_NUMBERS, concurrent verify calls create only one user.
```

**Done when:** a worker can register by OTP in the test client, refresh, log out, and the old refresh token no longer works.


## V3 mandatory acceptance criteria
Atomic OTP, access-session checks, phone recovery and role-aware account status per M7. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
