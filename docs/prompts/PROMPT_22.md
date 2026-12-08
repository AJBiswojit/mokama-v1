<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_J_security_privacy.md`
- `docs/guide/PART_K_testing.md`
- `docs/guide/PART_L_deployment.md`

---

## PROMPT 22: Hardening, performance and observability
**Depends on:** 21 (or 20 if the provider is pending). **Read:** Part J, Part K, Part L.

```text
TASK: Harden the system and prove it under load.

ENVIRONMENT NOTE: the Arena sandbox has only 2 vCPUs and about 4 GB RAM, so load, chaos and backup-restore tests must be written here but RUN on my own machine or staging. Say clearly in your report which tests you could not run in the sandbox.

BUILD
1. Security review against Part J: write docs/SECURITY_REVIEW.md with each item marked pass/fail and fix every fail. Run pip-audit and fix or document findings. Add security headers, strict CORS, body size limits, request timeouts, and a global exception handler that never leaks stack traces.
2. Authorisation sweep: write an automated test that enumerates every route and asserts it requires the right auth and role; a second test that checks object-level access (user A cannot read or change user B's jobs, requests, payments, disputes, files).
3. Performance: use EXPLAIN (ANALYZE) on the hot queries (worker search, job feed, my jobs, scheduler claim, notifications list). Add or fix indexes. Record results in docs/PERFORMANCE.md. Target: p95 under 300 ms for search and feed at 100k workers and 50k jobs (seed a synthetic dataset with a script).
4. Load tests with Locust: login flow, search, 200 concurrent request-accept races, webhook flood of 500 events per minute, SSE with 2,000 connections. Record the results.
5. Chaos tests: kill the worker process during release, kill Redis for 30 s, delay the provider by 20 s, run two schedulers, restore the database from a backup. Describe the observed behaviour and fix any lost or duplicated money event.
6. Metrics (Prometheus format, /metrics protected): otp_sent_total by channel and result, otp_verify_fail_total, request_accept_latency, scheduler_lag_seconds, scheduled_actions_failed_total, outbox_backlog, tranches_by_status, stuck_tranches, provider_errors_total, webhook_invalid_signature_total, ai_calls_total and cost, notifications_failed_total. Provide Grafana dashboard JSON or an equivalent description and alert rules (scheduler lag over 60 s, stuck tranches over 0 for 30 minutes, webhook signature failures, ledger verify failure, OTP send spike).
7. Structured logs with request id, user id (hashed), route, latency; error tracking integration (Sentry optional).
8. Backups: scripted daily PostgreSQL backup with point-in-time recovery notes, and a documented restore drill that you actually performed in a test environment.
9. OpenAPI polish: tags, summaries, examples, error codes catalogue in docs/ERROR_CODES.md.
```


## V3 mandatory acceptance criteria
Run M8 adversarial tests, ledger property tests, isolation, CI matrix and restore drill. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
