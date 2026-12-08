<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_E_state_machines_rules.md`

---

## PROMPT 02: Database schema and migrations
**Depends on:** 01. **Read:** Part D (all), Part E1-E7.

```text
TASK: Implement the complete database schema from Part D as SQLAlchemy 2.0 models plus Alembic migrations.

BUILD
1. One model file per area under app/db/models/ (identity, reference, jobs, work, payments, disputes, trust_ops). Use UUID primary keys, timestamptz, BIGINT paise fields, text + CHECK constraints for status fields (generate the CHECK lists from Python Enum classes so code and database cannot drift).
2. Alembic migrations (split by area, in dependency order). The first migration creates extensions: pgcrypto, btree_gist, pg_trgm, citext.
3. Implement ALL special constraints from Part D exactly:
   - booking_reservations EXCLUDE USING gist for worker time overlap, and the employer_id <> assigned_worker_id check
   - partial unique index: one PENDING job_request per job
   - UNIQUE (job_id, worker_id) on job_requests
   - partial unique: one open dispute per work day / session
   - partial unique on scheduled_actions (action_type, entity_id) for pending/running
   - escrow_tranches amount check (released + refunded <= amount)
   - all UNIQUE keys listed (idempotency keys, provider event id, provider order id)
4. A migration that creates a restricted application role and REVOKEs UPDATE and DELETE on ledger_entries, audit_log, honour_events, job_status_events. Document how the app connects with that role in docker-compose and .env.example.
5. A deferred constraint trigger that rejects any ledger entry group whose debits and credits do not match and nightly verifier.
6. Repository base classes only (no business repositories yet).

TESTS (integration, real PostgreSQL):
- migrations apply on an empty database and downgrade cleanly
- two overlapping bookings for one worker are rejected by the database
- a second PENDING request for the same job is rejected
- updating or deleting a ledger entry as the app role fails
- a tranche with released + refunded > amount is rejected
- status CHECK lists match the Python enums
```

**Done when:** `make migrate` on an empty database succeeds; all constraint tests pass.


## V3 mandatory acceptance criteria
Implement every M2 schema addition and invariants, migration tests and restricted role. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
