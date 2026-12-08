<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`

---

## PROMPT 24: Final audit
**Depends on:** 23. **Read:** the whole guide.

```text
TASK: Audit the finished backend against docs/guide/ (canonical modular requirements) and produce docs/AUDIT_REPORT.md. Then fix every failure you can and list what remains.

CHECK EACH OF THESE AND MARK PASS/FAIL WITH EVIDENCE (file, test name, or command):
1. Part A4: every lesson from the old system has a fix and a test.
2. Part E11: every timer type is registered, has a handler, is scheduled by the right transition, is cancelled when pointless, and has a time-travel test.
3. No promise without an engine: search all notification templates and API descriptions for "automatically", "will be", hours or minutes; each must map to a timer or an engine.
4. Part G: every endpoint exists, with the right auth and role; no extra undocumented endpoints.
5. Part D: every constraint exists in the database (list them and show a test that triggers each).
6. Escrow: all 15 scenarios in F13 pass; ledger invariants hold after the full test suite; no code path moves money without a ledger group and an idempotency key; no external call inside a transaction (write a test or a lint rule that detects it).
7. Concurrency: parallel accept, parallel funding, parallel release, parallel dispute decisions, two schedulers.
8. Privacy and security: Part J checklist; response schemas never leak private fields; Aadhaar numbers are rejected; logs contain no OTPs, tokens or full phone numbers (grep the test logs).
9. Statelessness: start two API instances and two workers and run the end-to-end suite against both.
10. Docs: README, runbooks, error codes, decisions, go-live checklist are complete and accurate.
11. Open questions: list every assumption recorded in docs/DECISIONS.md that still needs a human decision.

OUTPUT: a table of checks with PASS/FAIL, the fixes made, and a prioritised list of remaining risks.
```


## V3 mandatory acceptance criteria
Audit every M contract, timer, endpoint, schema and release gate; do not mark unrun tests PASS. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
