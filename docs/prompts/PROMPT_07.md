<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_G_api.md`

---

## PROMPT 07: Notifications
**Depends on:** 06. **Read:** Part D7, Part E (all notification triggers), Part G7.

```text
TASK: Build the notification system: store, templates, channels, realtime.

BUILD
1. notify(user_id, type, params, entity_type, entity_id, priority) writes a notifications row, then queues deliveries for the user's channels. It is always called inside the business transaction through the outbox, never directly from a router.
2. Template catalog in app/modules/notifications/templates/{en,hi,or}.json keyed by type code. Required types (every one MUST have all three languages; a test fails if any is missing):
   request_received, request_accepted, request_rejected, request_expired, funding_needed, funding_reminder, funding_expired, booking_funded, worker_arrived, arrival_auto_confirmed, work_finished_review_started, approval_reminder, work_auto_approved, payment_released, payment_failed_needs_action, refund_issued, no_show_reminder, no_show_declared, job_cancelled, cancellation_compensation, wage_proposal_received, wage_proposal_decided, dispute_raised, dispute_response_due, dispute_decided, hold_expiry_warning, account_approved, account_rejected, account_suspended, honour_changed, payout_kyc_status, match_blast_new_job, interest_received, plus admin-only: approval_overdue, dispute_sla_24h, dispute_sla_48h, dispute_overdue, stuck_payment, reconciliation_mismatch.
3. Channels: in_app (always), sms (critical types only), whatsapp (optional, user preference), email (only if email verified, for receipts). Delivery interface per channel with fake adapters. Retries with backoff. Respect quiet hours for non-critical SMS (default 21:00-07:00 IST, from settings). Critical types: funding_needed, payment_released, no_show_declared, dispute_decided, account_approved/rejected.
4. Realtime: GET /me/stream (Server-Sent Events) backed by Redis pub/sub per user. Works across multiple API instances. Heartbeat every 20 s. Clients reconnect and fetch missed items using Last-Event-ID or the unread list.
5. Endpoints: list (cursor), unread count, mark read, read all, preferences (channels per category).
6. Rate limit outgoing messages per user per day to stop accidental floods.
7. The outbox publisher worker (workers/outbox_publisher.py): claims unpublished events with SKIP LOCKED, dispatches handlers, marks published, retries with backoff.

TESTS: every type has en/hi/or text, delivery fallbacks, SSE delivers to a connected client through Redis from a second app instance, quiet hours, preference handling, outbox retry and exactly-once effect through idempotent handlers.
```


## V3 mandatory acceptance criteria
Durable notification dedupe, preferences, SSE session revocation and reconnect replay. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
