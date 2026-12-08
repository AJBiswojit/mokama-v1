<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_A_read_first.md`
- `docs/guide/PART_F_escrow.md`

---

## PROMPT 21: Real payment provider adapter
**Depends on:** 20 and written confirmation from the provider (see A2). **Read:** Part A2, Part F3, F6, F12.

```text
TASK: Implement the real adapter for the provider I have been approved with: [PROVIDER NAME HERE].

ENVIRONMENT NOTE: the sandbox cannot reach payment provider hosts, so sandbox contract tests are written and marked integration but RUN by me on my own machine.

BEFORE CODING
1. Read the provider's CURRENT official documentation for: vendor/linked-account creation and KYC, order creation with split and deferred/held settlement, releasing or changing the settlement date, refunds (before and after release), webhooks and signature verification, sandbox setup, rate limits, and the maximum hold period.
2. Write docs/PROVIDER_NOTES.md listing: the exact endpoints you will call, the maximum hold period, fees, KYC requirements for UPI vs bank vendors, webhook event names and their mapping to our normalised events, and every point you are unsure about. If the documentation is unclear on any point, STOP and list the questions instead of guessing.

BUILD
1. providers/<name>.py implementing the full PaymentProvider Protocol with idempotency references derived from tranche ids, typed errors for temporary/permanent/validation failures, timeouts and retries.
2. Signature verification per the provider's rules using the raw request body and constant-time comparison.
3. Mapping of provider events to the normalised ProviderEvent types in F3.
4. A sandbox contract test suite (marked integration, skipped without credentials) that runs the same scenarios as the mock tests: fund, release, refund, partial refund, duplicate webhook, vendor KYC failure.
5. A feature flag rollout plan: PAYMENT_MODE=ESCROW only for a whitelist of users first (setting PAYMENT_ESCROW_USER_WHITELIST), then everyone.
6. A go-live checklist in docs/GO_LIVE.md: live keys in secret storage, webhook URL registered, test transactions of small amounts, reconciliation run reviewed, support runbook ready.

DO NOT change any job, work, or dispute code. Only the adapter, the factory, config, and docs.
```


## V3 mandatory acceptance criteria
M9 written approval, actual capabilities and status lookup; STOP unsupported money operations. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
