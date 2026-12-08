<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_L_deployment.md`

---

## PROMPT 23: Deployment, CI/CD, runbooks
**Depends on:** 22. **Read:** Part L.

```text
TASK: Prepare production deployment.

BUILD
1. Production Dockerfile (multi-stage, slim, non-root, read-only filesystem where possible), docker-compose.prod.yml (or Kubernetes manifests if I tell you I use them) with api (2 replicas), worker (2 replicas), scheduler (1+ replicas, safe to run 2), reverse proxy with TLS, health checks, resource limits.
2. Migration strategy: a one-off "migrate" job that runs before the new version starts; backwards-compatible migrations only (expand, migrate, contract). Document how to roll back.
3. Secrets: no secrets in images or the repo; env or secret manager; rotation steps for JWT_SECRETS, OTP_HMAC_SECRET, provider keys.
4. CI/CD: build, test, scan the image, push, deploy to staging automatically, deploy to production by manual approval. Staging uses the mock provider and fake senders; it must refuse real SMS.
5. Environments: dev, test, staging, prod, each with its own database and keys. Seed script for staging data.
6. Runbooks in docs/RUNBOOKS.md, each with symptoms, checks, and exact steps: stuck payment, provider outage, SMS provider outage (switch provider or channel), scheduler not running, webhook flood or invalid signatures, database failover/restore, suspected breach, mass OTP abuse, dispute backlog, reconciliation mismatch.
7. Capacity notes: connection pool sizes, worker concurrency, expected load for the first 10,000 users, and when to scale what.
8. A pre-launch checklist in docs/LAUNCH_CHECKLIST.md covering legal (privacy notice text reviewed by a lawyer, terms of service, payment structure reviewed by a CA), SMS sender/template registration, provider KYC for the company, support contact, and admin staffing for approvals and disputes.
```


## V3 mandatory acceptance criteria
M9 release gates, pilot cost cap and support runbooks; prove staging before launch. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
