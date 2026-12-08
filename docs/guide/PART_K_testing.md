> V3: read [Part M](PART_M_v3_contracts.md) alongside this part. It supersedes conflicting legacy wording.

# PART K: TESTING PLAN AND DEFINITION OF DONE

## K1. Test layers

| Layer | What | Tools |
|---|---|---|
| Unit | Pure rules: ranking score, rounding, honour deltas, state-transition tables | pytest |
| Integration | API + real PostgreSQL + Redis (docker) | pytest-asyncio, httpx |
| Concurrency | Parallel accepts, funding, releases, decisions, two schedulers | asyncio.gather, real DB |
| Time-travel | Timers and deadlines using FrozenClock + `scheduler.tick()` | custom helper |
| Property | Ledger invariants, rounding sums | hypothesis |
| Contract | Real provider sandbox (optional in CI) | pytest marker |
| End-to-end | Whole journeys through the HTTP API | pytest |
| Load | Search, accept races, webhook flood, SSE | Locust |
| Chaos | Kill worker mid-release, Redis down, slow provider | scripts |

## K2. Required end-to-end journeys (all automated)
1. Worker registers → submitted → auto-approved. Employer registers → posts job.
2. Request → accept → fund → arrive → finish → approve → paid → completed (per-day, 3 days).
3. Hourly job through clock-in, clock-out, approval, payment.
4. Request ignored → expiry → honour penalty → job reopens.
5. Employer never funds → funding window expires → worker released.
6. Worker no-show → refund → reopen.
7. Employer silent → auto-approve → payment.
8. Dispute → freeze → admin split decision → two payouts → honour by outcome.
9. Wage reduction proposal accepted and rejected.
10. Employer cancels late → compensation → remaining refund.
11. Account rejected → fixes profile → approved.
12. User deletes account (blocked, then allowed after settlement).

## K3. Gates (CI must enforce)
- Lint, type check and security audit pass.
- Coverage: at least 85% for services and 100% of state-transition tables.
- Migrations apply from empty and from the previous release.
- No test uses real SMS, payment or AI providers.
- Every timer in E11 has a test.
- Permission matrix tests for user routes and admin routes.

## K4. Definition of Done for any module
- Code, migrations, tests, docs and error codes complete.
- Concurrency and failure paths tested.
- Notifications exist in en/hi/or.
- Audit entries for admin actions.
- `docs/CHANGELOG.md` updated, assumptions logged in `docs/DECISIONS.md`.
- Reviewed by a human who reads the code for money and permission paths.
