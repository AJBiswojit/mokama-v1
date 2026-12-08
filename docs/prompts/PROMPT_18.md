<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`
- `docs/guide/PART_G_api.md`
- `docs/guide/PART_J_security_privacy.md`

---

## PROMPT 18: Admin console APIs
**Depends on:** 17. **Read:** Part G8, Part D7, Part E (queues), Part J2.

```text
TASK: Complete the admin APIs listed in G8.

BUILD
1. Dashboard stats: users by status/role, queue sizes and overdue counts (approvals, disputes), jobs by status, funded amount in escrow now, released and refunded last 7/30 days, stuck payments, scheduler lag, failed notifications, AI usage and cost. Cache 30-60 seconds.
2. Users: list (filters, search by masked phone suffix, name), detail (profile, documents with audited access, honour events, jobs, disputes, risk flags), suspend/restore/delete (reason required, sessions revoked, notifications sent). Delete is blocked while money is pending.
3. Jobs: list and detail, hide/unhide, force-close with settlement (use the cancel_with_settlement logic and require a reason; admin chooses refund-all or compensation per E9).
4. Risk flags: list, review, dismiss, escalate to suspension.
5. Payments console: tranches list with filters, stuck list, retry release/refund, manual release/refund with maker-checker above the threshold, reconciliation runs/items and resolve, ledger view per job. All audited with reasons.
6. Settings: typed editor with ranges and descriptions, audit log of changes, live effect without restart.
7. Audit log viewer with filters (actor, entity, date) and CSV export (super_admin).
8. Data requests queue (Prompt 20 completes the processing).
9. A role-permission matrix test: for each admin endpoint, assert the allowed and denied roles from G8.

TESTS: permission matrix, force-close money outcomes, delete blocked with pending money, maker-checker rules (same admin cannot approve their own request), settings validation and audit, stats correctness on a seeded dataset.
```


## V3 mandatory acceptance criteria
Maker-checker, appeals, safety reports/blocks and support queues per M6/M7. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
