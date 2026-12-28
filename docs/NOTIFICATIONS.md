# Notifications, delivery and operations (Prompt 07)

## Scope and safety status

Prompt 07 reuses `notifications`, `notification_deliveries`,
`notification_preferences`, `outbox_events`, the existing `Base`, session factory,
Unit of Work, Redis namespace, ARQ worker process and trusted Prompt 06 recovery
finalizer. Migration `1bd7c0ba45f3` is the sole Alembic head and adds no tables.
The HTTP layers follow router → service → repository. A owning business
transaction writes its existing event intent atomically; this feature does not
invent new workflow producers, rewrite event keys, or route OTP/PIN material
through notifications.

The catalogue began with the 39 approved notification codes in each of `en`,
`hi`, and `or`, plus five integrations for existing verification/profile/
recovery events and one Prompt 08 integration (`honour_appeal_decided`,
covering both appeal outcomes and any resulting correction in a single
message). Catalogue JSON ships as package data. Every materialized row
stores the language, stable template version and rendered title/body snapshot;
old rows are never re-rendered against a changed catalogue. The current
catalogues have no user-controlled HTML or expression evaluation. Hindi and
Odia are unreviewed machine translations; no production template registration
IDs are claimed. Six administrative-only codes cannot be materialized into a
user inbox. (Prompts 08-12 extended the catalogue; the current totals are 50
types, 44 required — see the Prompt 12 section at the end of this document.)

Production SMS, WhatsApp and email adapters are not registered. The disabled
adapter never reports success; production rejects test-only adapters. No
provider has been approved, and provider-specific callback authentication,
rate cards, daily quotas, spend ceilings, throughput and operating budgets are
not available. The nullable `NOTIFICATION_{SMS,WHATSAPP,EMAIL}_{USER_DAILY_CAP,
GLOBAL_DAILY_CAP,DAILY_SPEND_CAP_PAISE}` registry values remain unverified and
unset; every external channel fails closed until provider and quota prerequisites
are explicitly approved. Push remains deferred. The code does not claim
exactly-once provider delivery.

## User API (`/api/v1`)

Every route requires the normal bearer-authenticated current-user dependency;
no tokens are accepted in query strings. Responses are `Cache-Control: no-store`.
Ownership is enforced in the service and repository; missing and other-user
notification IDs return the same generic not-found error. Response objects use
an explicit allowlist and never include provider data, recipient addresses,
raw evidence, event payloads or internal error details.

| Method and path | Behavior |
| --- | --- |
| `GET /me/notifications?limit=&cursor=` | Stable descending created-time/UUID keyset page, bounded by configured page maximum, with items, `has_more`, `next_cursor`, and unread count in the same listing response. |
| `POST /me/notifications/{id}/read` | Idempotently mark one owned inbox item read. |
| `POST /me/notifications/read-all` | Idempotently update unread rows in one SQL statement/transaction and return the affected count. |
| `GET /me/notification-preferences` | Return supported channels/event classes with effective defaults and whether the value is explicit. |
| `PATCH /me/notification-preferences` | Accept a bounded `changes` list (`channel`, `event_class`, `enabled`); rejects unsupported pairs, disabling in-app, duplicate changes, and disabling the mandatory recovery SMS. |
| `GET /me/stream` | Authenticated Server-Sent Events, replayable with `Last-Event-ID`; 20-second heartbeat. |

There is deliberately no separate unread-count route. Cursor signatures include
the caller identity and query filters; cursors are opaque, expiring and invalid
for a different user or query. List paging uses `(created_at, id)` ordering.

The stream cursor signs a monotonically increasing per-user sequence, caller
and stream purpose. The sequence is incremented while locking the user row in
the same transaction that materializes the notification; this serializes
sequence assignment in commit order and avoids a late-commit item falling behind
a cursor. On connect/reconnect, the handler subscribes to a user-scoped Redis
Pub/Sub channel and then queries PostgreSQL. Pub/Sub messages are wake-up hints
only; every pass catches up from the database. An authenticated session/account
check runs before every emission and heartbeat, so revoked/expired sessions
close the stream. A per-user Redis lease bounds concurrent streams; disconnect
and shutdown unsubscribe and release it, with TTL recovery on process crash.
Each replay query is limited to 100 rows and no DB transaction/connection is
held for the stream lifetime.

## Channel and preference policy

- In-app delivery is always included and cannot be disabled.
- SMS is selected only for approved critical account/payment/booking events
  with an explicit SMS preference, plus the mandatory old-phone recovery
  security notice. The mandatory notice cannot be opted out.
- WhatsApp is selected only after explicit per-event opt-in.
- Email is limited to approved receipts, requires a verified address and an
  explicit per-event preference.
- Missing preference rows mean no external consent. Preference defaults are
  centralized in `channels.py`; preferences do not create delivery provider
  readiness.
- Noncritical SMS must defer during `21:00–07:00` Asia/Kolkata, using the
  existing typed `QUIET_HOURS` setting. It is not marked sent or delivered.
  Critical/mandatory events are not misclassified as noncritical.

## Transactional outbox and workers

`OutboxPublisher` uses PostgreSQL `FOR UPDATE SKIP LOCKED`. The claim
(transactionally committed before processing) increments a fencing token and
stores a random lease token and expiry. Processing and notification/delivery
materialization commit atomically with marking the source event processed.
The user row lock assigns a stream sequence. Redis publish occurs only after
commit and cannot be the durability mechanism. Unknown or invalid events are
terminal and observable; transient failures are retried and stored with a
safe error code. A late worker must still hold the current unexpired lease and
matching fence to complete.

ARQ polls durable work every five seconds. Prompt 09 remains the owner of the
future scheduler loop and its heartbeat. Prompt 09 may enqueue wake-up hints or
use scheduled-action leases, but notification correctness must continue to
come from PostgreSQL; no scheduler heartbeat is implied by the Prompt 07 worker.

Delivery processing claims queued rows with `SKIP LOCKED`, commits a lease/fence,
loads and revalidates the account/recipient and recovery identity, then commits a
submission reservation before calling an adapter. `assert_no_active_transaction`
protects every provider cost/submission boundary. A completion is persisted only
if the claim is still current and unexpired. Providers receive the stable
`operation_key`; each notification/channel has a unique operation row.

### Retry and crash semantics

Defaults are five outbox processing claims and five external submission
reservations; initial delay 30 seconds, exponential multiplier 2, deterministic
per-operation ±20% jitter, 15-minute maximum delay, and a 120-second initial
claim lease. The worker's adapter timeout extends its lease when configured,
with a 30-second completion margin. The attempt count increments in the durable
submission-reservation commit immediately before the external call. A crash
before reservation can be safely reclaimed without consuming a provider attempt.
A crash/timeout after reservation has an ambiguous outcome; the row is marked
uncertain and never automatically resubmitted. A definitive provider failure
may be retried only when the adapter explicitly marks it retryable; `Retry-After`
is never shortened. A negative or greater-than-policy `Retry-After` blocks
automatic retry instead of violating either the provider restriction or the
15-minute local cap. Provider acceptance is stored as `sent`/`accepted`, not
`delivered`. Late or duplicate receipts are processed without regressing a
confirmed state. These semantics reduce duplicate risk but cannot make a
network call exactly once.

The Redis quota limiter uses atomic shared sliding windows, with per-user,
global and spend reservations. Partial reservations are intentionally
conservative: if a later check denies, earlier quota slots remain consumed rather
than opening a cap bypass. Missing/invalid cap or cost configuration blocks the
external channel. There are no guessed quotas or cost amounts.

## Receipts and old-phone recovery

Only an internal `VerifiedReceipt` produced after a provider-specific verifier
has authenticated the raw callback may cross the persistence boundary. No
public arbitrary “mark delivered” endpoint or unapproved webhook auth contract
is exposed. Receipt identity is deduplicated by provider/event ID and bound to
provider, operation key, provider message ID, recipient-binding hash, outcome
and timezone-aware occurrence time. The database row cannot move backward from
confirmed delivery. Provider acceptance, worker attempts, outbox completion and
`notice_sent_at` are not proof of handset delivery.

For `recovery.old_phone_notice_requested`, the event contains only its existing
request ID. At materialization and immediately before SMS submission, code
rechecks the approved request, expiry, new-phone verification, review actor and
evidence, account ownership, current original verified phone and stored original
identity hash. It resolves the phone transiently from the existing user row and
never stores/logs the raw phone or evidence. The delivery uses the exact stable
operation `recovery.old_phone_notice_requested:<request-id>` and original
identity hash. If the identity cannot be bound safely, the operation is blocked
and observable.

Prompt 06's existing guarded finalizer reads only a database record with
`status=delivered`, `outcome=confirmed`, provider/message identity, receipt time,
matching request/operation and original identity. It preserves
`now >= max(not_before, confirmed_delivery_time + 24 hours)`. Prompt 06 owns the
final mutation. Production finalization remains blocked until provider receipt
authentication and recovery evidence policy are approved and verified; synthetic
evidence remains isolated to tests.

## Privacy, deployment and operator checklist

Never put OTP, PIN, password, access/refresh token, MFA/backup material, hashes,
document content, recovery evidence, raw phone, or provider secret in a
notification payload, rendered text, error response or log. Outbox failure logs
use event IDs, attempt counts and safe classification codes. The channel adapter
receives a transient recipient only after identity revalidation. API cursors are
signed and contain only position and expiry data.

Before enabling any production provider, a separate reviewed change must supply
provider-specific submit and receipt authentication contracts, secret handling,
recipient normalization/binding, documented retry/Retry-After behavior, verified
cost/rate-card values, per-user/global limits and spending ceilings, alerting,
runbooks and security review. Confirm the migration with the guarded migration
DB, run `alembic check`, exercise restricted `mokama_app` permissions for every
new DML path, and verify provider acceptance/receipt and ambiguous-crash cases
against deterministic adapters. No production secret belongs in this repo or a
request URL.

---

# Prompt 12 additions: request and booking notices

Six types added end to end, so the catalogue is now **50 types / 44 required**
(D-12-12). Each is present in `templates/en.json`, `hi.json` and `or.json`, in
`catalogue.REQUIRED_TYPES`, in the outbox→notification map
(`EVENT_NOTIFICATION_TYPES`) and in `EVENT_FIELDS`. `validate_catalogue_completeness()`
fails CI if any of those four places disagrees.

| Type | Event key | Recipient | Trigger |
| --- | --- | --- | --- |
| `request_received` | `request.sent:{request_id}` | worker | employer sends an offer |
| `request_accepted` | `request.accepted:{request_id}` | employer | worker accepts (RECORD_ONLY booking) |
| `request_rejected` | `request.rejected:{request_id}` | employer | worker declines |
| `request_withdrawn` | `request.withdrawn:{request_id}` | worker | employer withdraws, or the listing is cancelled |
| `request_expired` | `request.expired:{request_id}` | worker | `REQUEST_EXPIRE` handler, or expiry during a closing transition |
| `job_reopened` | `job.reopened:{job_id}:v{version}` | employer | an offer ended and the listing is live again |

## Payload discipline

Every payload carries exactly the routing minimum — `user_id`, `role`, and the
`request_id`/`job_id` identifiers — plus `payment_mode` on acceptance (it is
already disclosed to both parties, so repeating it leaks nothing new). No phone
number, address, offer terms, wage, token, or provider reference appears in any
notification payload or rendered body. Contact details are revealed only through
the authorized `GET /me/requests` projection at `booked`/`in_progress`, never
through a notification.

## Why `booking_funded` is never used here

A RECORD_ONLY booking involves no funding event. Emitting `booking_funded` would
tell both parties a financial operation happened when none did, and would poison
the later audit trail that Prompt 14 must be able to trust. `job_reopened` and
`request_accepted` carry the truthful message instead (D-12-12).

## Deduplication

Keys are derived from durable business identity, so a retried transition or a
replayed HTTP request cannot produce a second notification: `request.accepted:{id}`
is the same key on the first attempt and on any retry, and the outbox unique
constraint rejects the duplicate rather than sending twice. `job_reopened`
includes the job version so a genuine second reopening is a distinct occurrence.

## Localization status

The three new Prompt 12-specific bodies exist in `en`, `hi` and `or`. The Hindi
and Odia strings are unreviewed machine translations, exactly like the rest of the
catalogue; no production template registration IDs are claimed.

## Prompt 16 — hourly clock-out reminder (`clock_out_reminder`)

Owner decision O5' makes `SESSION_REMINDER` the only hourly clock-out reminder.
Prompt 16 adds **one** minimal localized notification for it, reusing the
existing template/outbox machinery rather than inventing a second reminder
channel:

| Type | Event key | Recipient | Trigger |
| --- | --- | --- | --- |
| `clock_out_reminder` | `work.clock_out_reminder:{session_id}:{user_id}:v1` (worker) / `…:employer` (employer) | worker + employer | `SESSION_REMINDER` handler, when a session is still `CLOCKED_IN` at its planned clock-out |

`clock_out_reminder` exists in `en`, `hi` and `or` with the same unreviewed
machine-translation caveat as the rest of the catalogue. Its payload is the
routing minimum (`user_id`) only — no minutes, wage, or location. The deprecated
`HOURLY_CLOCK_OUT_REMINDER` alias has no event type, no template and no handler.
No-show, approval-reminder, wage-proposal and external-payment messages reuse the
existing Prompt 15 types and localized templates unchanged.

## Prompt 17 — dispute notices

Prompt 17 maps dispute lifecycle events onto the existing catalogue:
`dispute_raised` (counterparty), `dispute_response_due` (counterparty at
+24 h without a response), `dispute_message` (each new party message/evidence
item; the one new REQUIRED template, en/hi/or), and `dispute_decided` (both
parties). SLA/digest admin alerts reuse the audited `dispute.admin_alert`
identity (`new_dispute`, `sla_24h`, `sla_48h`, `sla_72h_overdue`,
`overdue_digest`, `assigned`) rather than notification rows. Catalogue counts:
48 required types, 54 total.
