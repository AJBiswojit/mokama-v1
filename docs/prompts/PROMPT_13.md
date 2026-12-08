<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_A_read_first.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_F_escrow.md`

---

## PROMPT 13: Payments core (ledger, provider interface, mock provider, webhooks)
**Depends on:** 12. **Read:** Part A2, Part D5, Part F1-F3, F5, F6, F11.

```text
TASK: Build the payment foundation. No real provider yet: build the interface and a full MOCK provider.

BUILD
1. providers/base.py: the PaymentProvider Protocol and every request/result Pydantic model from F3, the normalised ProviderEvent types, and the typed errors (ProviderTemporaryError, ProviderPermanentError, ProviderValidationError).
2. providers/mock.py: full mock as described in F11: creates orders, fake checkout URL, dev-only endpoint /dev/mock-provider/pay/{order_id} that fires a correctly SIGNED webhook to our own endpoint, configurable failure modes (timeout, duplicate webhook, late webhook, payment failed, vendor KYC failed, outage), and a configurable maximum hold period. The dev endpoint must not exist when APP_ENV=prod.
3. Provider factory chosen by PAYMENT_PROVIDER and PAYMENT_MODE (MOCK, ESCROW, RECORD_ONLY). In RECORD_ONLY mode use the separate external-payment service in Part M; escrow operations are unavailable and never return a fake success.
4. Ledger service payments/ledger.py: post_group(entries, idempotency_key, tranche_id, reason) that validates debits == credits, positive amounts, known accounts, and inserts rows atomically; replays with the same idempotency_key return the existing group. Implement the postings P1-P5 from F5 as named functions (post_funded, post_release, post_payout_confirmed, post_refund, post_gateway_fee).
5. Balance queries: tranche_held(tranche_id), total_held(), per-job summary.
6. Outbox integration: a service call enqueue_provider_call(tranche_id, operation, idempotency_ref) writes a provider_calls row and an outbox event; a worker handler performs the call OUTSIDE any database transaction, records the response, handles retries (temporary errors: backoff; permanent errors: mark failed and alert).
7. payment_events inbox + webhook router POST /webhooks/payments/{provider}: read raw body, verify signature through the provider adapter, store the event (unique on provider event id; duplicate returns 200; durable pending inbox processing is recovered), return within 3 seconds, process asynchronously in the worker. Invalid signature returns 401 and increments a metric.
8. Payout account service and endpoints (G5): create vendor through the provider, status refresh, webhook vendor.kyc_updated updates payment_accounts, notify the worker (payout_kyc_status). Never store full bank or UPI numbers beyond the masked value.
9. Settings: PLATFORM_FEE_BPS, PLATFORM_FEE_PAYER, GATEWAY_FEE_PAYER, FULL_UPFRONT_MAX_DAYS, PROVIDER_MAX_HOLD_DAYS, HOLD_BUFFER_DAYS, MANUAL_RELEASE_APPROVAL_THRESHOLD_PAISE.

TESTS: ledger balance property test (hypothesis: random sequences of fund/release/refund never break invariants), idempotent replays, webhook signature accept/reject, duplicate webhook, webhook-before-response ordering, provider call retry with the same reference, mock failure modes, RECORD_ONLY behaviour.
```


## V3 mandatory acceptance criteria
M3 ledger groups/captures/operations/inbox; M4 external declarations and counterparty response. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
