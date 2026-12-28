> V3: read [Part M](PART_M_v3_contracts.md) alongside this part. It supersedes conflicting legacy wording.

# PART F: ESCROW PAYMENT DESIGN

## F1. Principles
1. **MoKama never holds money.** A licensed provider holds it (in its escrow or nodal arrangement). MoKama sends instructions and keeps a mirror ledger.
2. **Ledger first.** Every rupee movement is a pair of append-only ledger rows. The ledger is the answer to "where is this money?".
3. **Provider behind an interface.** Mock, Cashfree and Razorpay adapters all implement the same interface. Job logic never imports a provider SDK.
4. **Every provider call is idempotent**, using a reference built from the tranche id. A retry can never pay twice.
5. **Webhooks confirm, API calls request.** A tranche changes state only when the provider confirms (webhook, or a status poll if the webhook is late).
6. **No external call inside a database transaction.** Use the outbox: commit the intent first, call the provider after.
7. **Humans can always see and fix stuck money** through the admin payments console.

## F2. Funding model

| Job | Funding | Tranche size | Why |
|---|---|---|---|
| One-day job | `full_upfront` | 1 day's wage | Short hold |
| Multi-day job, total span within `FULL_UPFRONT_MAX_DAYS` (default 3) and within the provider's maximum hold | `full_upfront` (one tranche per day, all funded at booking) | Per day | Simple for employer |
| Multi-day job longer than that | `per_day_tranche` (rolling) | Per day | Keeps every hold short |
| Hourly job | `full_upfront` | `max_hours × rate` | Cap is the funded amount |

**Rolling funding rules (`per_day_tranche`):**
- Day 1 is funded to book the job.
- Day N+1 must be funded by `FUND_NEXT_DAY_BY` (default 20:00 IST on the evening before). Reminders at 18:00 and 19:30.
- If Day N+1 is still unfunded at `start − 1 hour`, the day becomes `UNFUNDED`. The worker is free to skip it without penalty. The employer gets honour −2. If unfunded for 24 hours, the job is cancelled for the remaining days and finished days stay paid.
- `hold_until` for a tranche = shift end + `HOLD_BUFFER_DAYS` (default 5: 1 day auto-approve + 3 days dispute window + 1 day buffer). **Check it against `PROVIDER_MAX_HOLD_DAYS`.** If the provider's limit is shorter, reject funding configurations that cannot meet the minimum approved review and resolution policy. Never promise users a window longer than the provider allows.
- Refund and release must happen before `hold_until`. A warning timer fires 24 hours before.

## F3. Provider interface (Python)

```python
class PaymentProvider(Protocol):
    name: str

    # Worker payout onboarding (vendor / linked account)
    async def create_vendor(self, req: CreateVendorRequest) -> VendorResult: ...
    async def get_vendor(self, vendor_id: str) -> VendorStatus: ...  # kyc status

    # Employer funding
    async def create_order(
        self, req: CreateOrderRequest
    ) -> OrderResult: ...  # amount, vendor split, hold_until, ref, expiry
    async def get_payment(self, provider_payment_id: str) -> PaymentInfo: ...

    # Holding and releasing
    async def set_hold(
        self, req: SetHoldRequest
    ) -> HoldResult: ...  # extend or set settlement eligibility date
    async def release(
        self, req: ReleaseRequest
    ) -> ReleaseResult: ...  # make vendor share eligible now (or transfer)
    async def refund(
        self, req: RefundRequest
    ) -> RefundResult: ...  # full or partial, idempotent ref

    # Events and reconciliation
    def verify_webhook(self, headers: dict, raw_body: bytes) -> ProviderEvent: ...
    async def list_transactions(self, on_date: date) -> list[ProviderTxn]: ...
```

- All request and result types are Pydantic models in `providers/base.py`.
- `ProviderEvent.type` is normalised to: `payment.captured`, `payment.failed`, `release.settled`, `release.failed`, `refund.processed`, `refund.failed`, `vendor.kyc_updated`.
- Raise typed errors: `ProviderTemporaryError` (retry), `ProviderPermanentError` (do not retry, alert), `ProviderValidationError`.

## F4. Flows

### Fund (employer pays into escrow)
1. Preconditions: job is `ACCEPTED_AWAITING_FUNDING` (or a rolling day is due), worker's payout account is `verified`, employer is active.
2. `POST /jobs/{id}/funding/orders` (idempotent) creates `escrow_tranches` in `PENDING_FUNDING` with `funding_deadline`, plus an outbox event.
3. Worker process calls `create_order`. Store `provider_order_id`. Return checkout parameters to the client.
4. Employer pays on the provider's page or SDK (UPI and others).
5. Webhook `payment.captured` arrives: verify signature, store in `payment_events`, then in one transaction: tranche → `FUNDED`, set `funded_at`, ledger posting P1, job → `BOOKED` when the booking funding predicate is satisfied, create `work_days` or session, schedule timers, notify both parties.
6. If the employer does nothing, `TRANCHE_FUNDING_EXPIRE` (30 minutes) expires the order. The employer may create a new order while the job funding window is still open.

### Release (worker gets paid)
1. Trigger: employer approves, auto-approval timer, dispute decision, or compensation rule.
2. In one transaction: lock tranche and check available unreserved funds and dispute permissions, tranche → `RELEASING`, reserve the amount in an independent payment operation; confirmed totals remain unchanged, outbox event `escrow.release_requested`.
3. Worker process calls `release`. On provider acknowledgement keep `RELEASING`.
4. Webhook `release.settled` → tranche → `RELEASED` (or `PARTIALLY_RELEASED` with a refund of the rest), ledger postings P2/P3 once per confirmed operation, notify worker "payment sent".
5. If `release.failed`: keep `RELEASING`, retry, and after 3 failures put the tranche in the admin "stuck payments" queue.

### Refund (employer gets money back)
Same pattern with `REFUNDING → REFUNDED`. Partial refunds when a release is partial.

### Dispute freeze
- On dispute creation: lock tranche, set `ON_HOLD_DISPUTE`, cancel `AUTO_APPROVE`, call `set_hold` to extend `hold_until` if possible.
- On decision: compute worker share and employer share from the decision, then run release for the worker share and refund for the employer share. Both calls use separate idempotency references.

### Compensation tranches
Cancellation compensation (E9) is carved out of an existing funded tranche: release the compensation amount to the worker, refund the remainder. No new money is needed.

### Top-up (bonus or extra hours)
Employer funds a new `topup` tranche linked to the same work day or session. It follows the same fund → approve → release path.

## F5. Ledger postings

Accounts: `EMPLOYER_PAID_IN`, `ESCROW_HELD`, `WORKER_PAYABLE`, `WORKER_PAID_OUT`, `EMPLOYER_REFUNDED`, `PLATFORM_FEE`, `GATEWAY_FEE`, `PLATFORM_FEE_CLEARING`.

| Event | Debit | Credit |
|---|---|---|
| P1 Funded (amount A) | `EMPLOYER_PAID_IN` A | `ESCROW_HELD` A |
| P2 Release (A, platform fee F) | `ESCROW_HELD` A | `WORKER_PAYABLE` A−F, `PLATFORM_FEE` F |
| P3 Payout confirmed | `WORKER_PAYABLE` A−F | `WORKER_PAID_OUT` A−F |
| P4 Refund (R) | `ESCROW_HELD` R | `EMPLOYER_REFUNDED` R |
| P5 Gateway fee (when provider reports it) | `GATEWAY_FEE` G | `PLATFORM_FEE_CLEARING` G (separate from wage escrow) |

**Invariants (tested nightly and in property tests):**
- Each `entry_group_id` balances (debits = credits).
- For every tranche: `amount = released + refunded + still_held`, and `still_held >= 0`.
- Sum of `still_held` over all tranches equals the balance the provider reports for held funds (within the reconciliation tolerance of 0).
- A tranche can be `RELEASED` or `REFUNDED` only once for the same amount (guarded by idempotency keys).

## F6. Webhook handling rules
- Endpoint: `POST /api/v1/webhooks/payments/{provider}`. Public, no login, **signature required**. Read the raw body before parsing.
- Store the event in `payment_events` first (unique on provider event id). If it already exists, return 200 and ensure pending processing remains recoverable.
- Respond quickly (under 3 seconds). Process in the worker if heavy.
- Process by **provider reference**, not by order of arrival. If an event arrives before your own API call returned, it must still work.
- Unknown order or tranche: store as unresolved, retry matching and alert.
- A payment that arrives after the tranche expired or the job moved on: auto-refund and notify, never silently keep it.
- A paid amount different from the tranche amount: mark mismatch, refund, alert.

## F7. Reconciliation and integrity jobs (daily, 03:00 IST)
1. Fetch the provider's transaction list for the day. Match by provider references.
2. Report: in provider but not in ledger, in ledger but not in provider, amount differs, status differs.
3. Write `reconciliation_runs` and `reconciliation_items`. Alert on any item.
4. Verify the ledger invariants in F5.
5. Detect stuck tranches: `RELEASING`, `REFUNDING`, or `PENDING_FUNDING` beyond their deadlines.
6. Detect upcoming `hold_until` within 24 hours.

## F8. Failure handling

| Failure | Behaviour |
|---|---|
| Payment abandoned or failed | Order expires, tranche `EXPIRED`, employer can retry inside the funding window |
| Duplicate webhook | Ignored through unique event id |
| Payment after expiry | Auto-refund, notify employer |
| Provider timeout on release | Retry with the same idempotency reference. First ask the provider for the status. |
| Vendor KYC on hold or failed | Release blocked. Notify worker with fix steps. Admin queue. Hold extended if possible. |
| Provider outage | Circuit breaker opens, calls queue, banner in admin console, jobs continue, release delayed (never cancelled) |
| Webhook signature invalid | 401, log, alert after 5 in 10 minutes |
| Worker deleted account with money pending | Block deletion until all tranches are settled |
| Hold about to expire with a dispute unresolved | Alert admin 24 hours before, extend hold if provider allows, otherwise super_admin must decide |

## F9. Worker payout onboarding
- Worker adds a UPI ID or bank account in the app. The backend sends it to the provider (`create_vendor`). **Do not keep the full number in your own database** unless required and encrypted.
- Show status: not started, pending, verified, failed (with a reason code and a fix hint).
- Name match: the provider's verified account holder name should resemble the profile name. If it does not, send to the admin queue.
- Vendor KYC rules differ by provider and amount. Confirm them before launch. Rural workers may lack documents, so test this early with real people.

## F10. Fees
- Settings: `platform_fee_bps` (default 0), `PLATFORM_FEE_PAYER` (worker, employer, split), `GATEWAY_FEE_PAYER` (platform default).
- Show the exact amounts to the employer before payment: wage, fee (if any), total.
- Show the worker what they will receive.
- GST and tax treatment of any fee: confirm with a chartered accountant before charging.

## F11. Mock provider (build this first)
- Database-backed behaviour that mimics the provider: creates orders, produces a fake checkout URL, and exposes `/dev/mock-provider/pay/{order_id}` (dev only) which fires a signed webhook to your own endpoint.
- Supports configurable failures: slow, timeout, duplicate webhook, late webhook, payment failed, vendor KYC failed.
- Enforces a **maximum hold** setting so you can test hold-expiry behaviour.
- The full automated test suite uses the mock provider only.

## F12. Mapping to real providers (verify every call against current documentation)

| Concept in this guide | Cashfree Easy Split | Razorpay Route |
|---|---|---|
| Worker payout account | Vendor (needs KYC; UPI or bank) | Linked account (needs KYC) |
| Employer payment | Order with split allocated to vendor | Order/payment with transfers |
| Hold | Deferred settlement: settlement eligibility date for the order and vendor | Transfer with settlement deferred or on hold |
| Release | Set vendor settlement eligibility date to now | Release the hold on the transfer |
| Refund before release | Refund to employer | Refund / reverse the transfer |
| Limits to confirm | Maximum deferral date, whether deferral must be enabled by their team | Eligibility (turnover and payer-payee rules in Part A2) |

## F13. Escrow test scenarios (all must pass)
1. Happy path, one-day job, employer approves, worker paid, ledger balances.
2. Employer silent for 24 hours, auto-release happens.
3. Employer disputes, funds freeze, admin favours worker, payout happens, honour changes only for the employer.
4. Admin splits 70/30, both payouts happen once.
5. Worker no-show, full refund, worker −8, job reopens.
6. Employer cancels 20 hours before start: full refund. Cancels 5 hours before: 25% compensation, rest refunded. At 12h+1s: full refund/no Honour; exactly 12h: 25% compensation/no Honour; at 12h−1s: 25% compensation/employer −3 Honour.
7. Duplicate `payment.captured` webhook processed once.
8. Late payment after expiry is auto-refunded.
9. Release call times out then succeeds on retry, no double payout.
10. Two admins click "release" at the same instant, one payout.
11. Multi-day job: Day 2 unfunded, day marked UNFUNDED, worker free, employer −2.
12. Wage reduction proposal accepted, difference refunded.
13. Hold about to expire with open dispute triggers alert.
14. Reconciliation finds a missing-in-ledger payment and reports it.
15. Provider outage: release queued, completes after recovery.
