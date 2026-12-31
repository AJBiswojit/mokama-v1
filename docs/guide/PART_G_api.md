> V3: read [Part M](PART_M_v3_contracts.md) alongside this part. It supersedes conflicting legacy wording.

# PART G: API SURFACE

All paths are under `/api/v1`. "Auth" column: **P** public, **U** logged-in user, **W** worker role, **E** employer role, **A** admin (with admin role noted).

## G1. Auth

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | /auth/otp/send | P | Send OTP (`phone`, `purpose`, `role_intent`, `captcha_token`) |
| POST | /auth/otp/verify | P | Verify OTP, create user if new, issue tokens |
| POST | /auth/refresh | P | Rotate refresh token |
| POST | /auth/logout | U | Revoke this session |
| POST | /auth/logout-all | U | Revoke all sessions |
| GET | /auth/sessions | U | List devices |
| DELETE | /auth/sessions/{id} | U | Revoke one device |
| POST | /auth/pin/set | U | Set PIN (needs a fresh OTP login) |
| POST | /auth/pin/login | P | Login with phone + PIN |
| POST | /auth/pin/reset | U | Reset PIN after OTP |
| POST | /auth/phone-change/start | U | Begin phone change |
| POST | /auth/phone-change/confirm-old | U | OTP to old number |
| POST | /auth/phone-change/confirm-new | U | OTP to new number |
| POST | /auth/phone-recovery/start | P | Submit old identity phone, verified-new-phone target and evidence; pending only |
| POST | /auth/phone-recovery/confirm | P | Verify new-phone OTP; retain request for review/cooldown, never auto-approve |
| POST | /auth/email/add, /auth/email/verify | U | Optional email |
| POST | /admin/auth/login, /2fa, /refresh, /logout | P/A | Admin login |
| POST | /admin/auth/2fa/setup, /2fa/confirm, /password/change | A | Admin security |

## G2. Users, profiles, files

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET/PATCH | /me | U | Account and language |
| POST | /me/roles | U | Add the other role |
| GET/PATCH | /me/worker-profile | W | Worker profile |
| PUT | /me/worker-profile/trades | W | Up to 3 trades |
| POST | /me/worker-profile/availability | W | Available on/off |
| GET/PATCH | /me/employer-profile | E | Employer profile |
| POST | /me/files/presign | U | Get upload URL |
| POST | /me/files/{id}/complete | U | Confirm upload |
| GET | /me/files/{id}/url | U | Short-lived download URL |
| GET/POST | /me/verification-documents | U | Optional badges |
| POST | /me/submit-for-review | U | Submit a role for review |
| GET/POST | /me/consents | U | Consent records |
| GET | /workers/{id}, /employers/{id} | U | Limited public profile |
| POST | /me/data-requests | U | Export, correct or delete request |

## G3. Reference

`GET /ref/states`, `/ref/districts?state_id=`, `/ref/blocks?district_id=`, `/ref/trades`, `/ref/employer-categories`, `/ref/config` (public timer lengths, so the frontend never hard-codes them). All public and cached.

## G4. Jobs, discovery, requests

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | /jobs | E | Create job (also triggers match blast) |
| GET | /jobs/{id} | U | Job detail (visibility rules apply) |
| PATCH | /jobs/{id} | E | Edit while OPEN only |
| POST | /jobs/{id}/cancel | E/W | Cancel with reason (refund rules apply) |
| GET | /me/jobs?status= | U | My jobs |
| GET | /workers/search | E | Ranked worker search |
| GET | /jobs/feed | W | Open jobs near me in my trade (flag `WORKER_BROWSE_ENABLED`) |
| POST/DELETE | /jobs/{id}/interest | W | "I am interested" (not an assignment) |
| GET | /jobs/{id}/interests | E | Workers who showed interest |
| POST | /jobs/{id}/requests | E | Send a request to one worker |
| POST | /jobs/{id}/requests/{rid}/withdraw | E | Withdraw while pending |
| GET | /me/requests | W | My pending and past requests |
| POST | /requests/{id}/accept, /reject | W | Respond |
| POST | /jobs/{id}/no-show/decision | E | Reopen or cancel after a no-show |

## G5. Payments

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | /me/payout-account | W | Add or change payout account |
| GET | /me/payout-account | W | Status |
| POST | /me/payout-account/refresh | W | Re-check KYC status |
| POST | /jobs/{id}/funding/orders | E | Create funding order (idempotent) |
| GET | /jobs/{id}/payments | E/W | Tranches and ledger summary |
| GET | /payments/tranches/{id} | E/W | One tranche |
| POST | /webhooks/payments/{provider} | P (signature) | Provider events |
| GET | /me/payments | U | My payment history |

## G6. Work execution

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | /work-days/{id}/arrive | W | Mark arrival |
| POST | /work-days/{id}/confirm-arrival | E | Confirm arrival |
| POST | /work-days/{id}/finish | W | Work finished at/after shift end, starts the 24h review |
| POST | /work-days/{id}/early-finish-requests | W | Request mutual early finish inside [end−60m, end) |
| POST | /work-days/{id}/approve | E | Approve (optional bonus) |
| POST | /work-days/{id}/mark-absent | E | Mark absent |
| POST | /work-days/{id}/report-no-show | E | Report no-show early |
| POST | /work-days/{id}/wage-proposals | E | Propose reduce or bonus |
| POST | /wage-proposals/{id}/accept, /reject | W | Respond |
| POST | /early-finish-requests/{id}/accept, /reject | E | Accept (finishes the day) or reject a mutual early-finish request |
| POST | /sessions/{id}/on-the-way, /clock-in, /clock-out | W | Hourly flow |
| POST | /sessions/{id}/confirm-clock-in, /approve | E | Employer steps |

## G7. Disputes, notifications, honour, AI

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | /disputes | U | Raise a dispute |
| GET | /disputes/{id}, /me/disputes | U | View |
| POST | /disputes/{id}/messages, /evidence | U | Respond and add evidence |
| GET | /me/notifications | U | List |
| POST | /me/notifications/{id}/read, /read-all | U | Mark read |
| GET | /me/stream | U | Server-Sent Events |
| PATCH | /me/notification-preferences | U | Channels |
| GET | /me/honour | U | Score and history with reasons |
| POST | /api/v1/ai/stt | E | Speech to text: multipart `file` (WAV only, up to 30 s, 6 MiB) and `language` (`or`, `hi`, `en`); active employer; `Cache-Control: no-store`; returns `transcript`, `locale`, `requested_language`, `detected_language`, `review_required`, `review_reason`; never creates a job |
| POST | /ai/jobs/parse | E | Text to job draft |
| POST | /ai/tts | U | Text to speech (cached) |
| POST | /ai/suggestions/{id}/feedback | U | Accepted or corrected |

## G8. Admin (all under `/admin`, role in brackets)

| Path group | Endpoints | Roles |
|---|---|---|
| Dashboard | GET /admin/stats (users, jobs, funded amount, disputes, SLA) | all |
| Approvals | GET /admin/approvals; POST /admin/approvals/{id}/approve, /reject | moderator+ |
| Users | GET /admin/users, /admin/users/{id}; POST suspend, restore, delete | moderator+ (delete: super_admin) |
| Jobs | GET /admin/jobs; POST hide, unhide, force-close | moderator+ |
| Disputes | GET queue, detail; POST assign, message, decide | moderator+ |
| Payments | GET tranches, stuck; POST retry, manual-release, manual-refund (second approver above threshold) | super_admin (view: support) |
| Reconciliation | GET runs, items; POST items/{id}/resolve | super_admin |
| Honour | POST /admin/honour/adjust (reason required) | moderator+ |
| Settings | GET/PUT /admin/settings | super_admin |
| Audit | GET /admin/audit-log | super_admin |
| Risk | GET /admin/risk-flags; POST review | moderator+ |
| Admin users | CRUD /admin/admin-users | super_admin |
| Data requests | GET queue; POST complete | super_admin |
| AI | GET /admin/ai/usage; POST /admin/disputes/{id}/ai-summary | moderator+ |
| Ops | GET /healthz, /readyz, /metrics | internal |

## G9. V3 APIs (normative contracts in Part M)
- External payment declarations and confirm/contest for day/session; see M4.
- GET /payments/tranches/{id} exposes order readiness and independent operations (authorized parties only).
- POST /me/honour/events/{id}/appeals; admin list/review.
- POST /me/reports; GET /me/reports; POST/DELETE /me/blocks/{user_id}; admin report queue/decision.
- GET /me/jobs includes assignment, work and settlement dimensions.
- All state mutations require idempotency and ownership.

## G10. Prompt 07 notifications API (implemented; provider send is fail-closed)

All paths are under `/api/v1`, require the current authenticated user and return
`Cache-Control: no-store`:

| Method | Path | Contract |
| --- | --- | --- |
| GET | `/me/notifications?limit=&cursor=` | Owner inbox, stable keyset page, `has_more`/`next_cursor`, and unread count in this response. No separate unread-count route. |
| POST | `/me/notifications/{notification_id}/read` | Idempotent owner-only read marker; cross-owner and missing IDs share generic not-found. |
| POST | `/me/notifications/read-all` | Idempotently marks currently unread rows in one statement/transaction. |
| GET | `/me/notification-preferences` | Supplemental read of supported event/channel preferences and defaults. |
| PATCH | `/me/notification-preferences` | Bounded `changes` array of `channel`, `event_class`, and `enabled`; unsupported pairs and disabling in-app/mandatory recovery SMS fail validation. |
| GET | `/me/stream` | SSE with signed `Last-Event-ID` replay, 20-second heartbeat; no query-string token. |

Inbox cursors bind caller, filters and expiry. Notifications contain only an
explicit public allowlist and frozen rendered content. Background events use
the saved user language; API error messages negotiate from `Accept-Language`
with English fallback. The 39 required codes ship in versioned `en`, `hi` and
`or` catalogue files. Hindi/Odia are machine-generated and unreviewed.

The SSE database sequence is serialized by a per-user row lock and committed
with the notification, so a late commit cannot be skipped by replay. Redis
Pub/Sub is only a wake-up hint; PostgreSQL is always queried for catch-up.
Session/account validity and access-token expiry are rechecked on emissions and
heartbeats. Connections are per-user bounded, replay batches are capped, and a
stream does not hold a database connection for its lifetime.

For outbox, delivery, provider acceptance versus delivery, retry/lease/crash
semantics, privacy, recovery identity binding and production prerequisites, see
[`../NOTIFICATIONS.md`](../NOTIFICATIONS.md). No real provider, callback
contract, production quota, spend budget or throughput is enabled or implied.
