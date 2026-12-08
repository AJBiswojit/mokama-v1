# V3 change summary and owner review

V3 preserves the product, stack, 25-prompt sequence and Arena/PR workflow of V2. It revises contracts and adds explicit acceptance criteria to every prompt. Part M has precedence over retained legacy examples, which may still contain older wording. The combined guide is regenerated from the modular source.

| Area | V3 decision |
|---|---|
| Payments | Independent capture, order and operation records; durable ledger groups; partial funding and late capture recovery |
| Record-only | External payment declarations, partial confirmations, outstanding wages, non-payment dispute and no false escrow claims |
| Booking | Immutable assignment and terms snapshot, time-range reservations, safe reopening |
| Work | No unilateral wage reductions, integer hourly arithmetic, missed clock-out/finish escalation, earned wages protected |
| Disputes | Separate pre-release financial disputes from post-release complaints; no fictional fund recovery |
| Honour | No unanswered-request penalty; sequential clamping, scoped dedupe, anti-farming, appeal |
| Security | Immediate session revocation, atomic OTP, recovery review, file quarantine, role independence |
| Operations | Timer registry, lease fencing, evidence-based release gates, support reporting, pilot budget |
| Development | Module vs release tests; real work-row creation before dependent prompts; handovers and progress |

## Proposed product decisions for owner approval
- No worker commission during pilot; capped platform subsidy, no unattended spending.
- No overnight jobs in v1; one worker per assignment; multiple assignments can preserve reopening history.
- 24-hour availability expiry, 24-hour missing-completion escalation, 24/72-hour external-payment support reminders, no automatic payment acknowledgment.
- No penalty for missed requests; fast acceptance bonus only after confirmed booking, capped daily.
- No unilateral hourly wage reduction; disputes require explicit fault attribution.
- One owner-selected Odisha district and invited cohort first; exact cohort, district and budget remain owner decisions.

## Limitations and blockers
This is a specification revision, not generated backend code. No payment provider approval, current legal verification, native-language validation, real sandbox capability report, database migrations, load tests or deployment tests were obtained. The embedded PostgreSQL dependency is retained from V2; Python package versions must be captured from successful Arena preflight and pinned, not guessed. Existing legacy examples are retained for context where not directly edited; Part M takes precedence and Prompt 24 must audit implementation against it. Do not use this package as evidence of launch readiness.
