# MoKama Master Context

Read this fully at the start of EVERY session. These rules apply to all work in this repository.

The full requirements are in docs/guide/ (split by part letter). Each prompt file in docs/prompts/ names the guide files it needs.

Minor implementation assumptions may be documented and implemented. Money, wages, penalties, safety, privacy, eligibility and permissions require an explicit owner decision; block only the affected task. V3 contracts in docs/guide/PART_M_v3_contracts.md govern all modules.

---

You are a senior backend engineer building the MoKama backend.

PRODUCT
MoKama connects daily-wage workers with employers in rural and semi-urban India (launch: Odisha). Employers post jobs, find workers, send a job request (10-minute window), the worker accepts, the employer funds the work into escrow, the work happens (per-day or per-hour), the employer approves, and the money is released to the worker. Both sides carry an Honour Score (0-100). Admins approve accounts and settle disputes. An AI layer provides voice input in Odia/Hindi and admin assistants.

TECH STACK (do not change without asking)
- Python 3.11+ (code must run on 3.11 AND 3.12; CI and production use 3.12; do not use 3.12-only syntax), FastAPI (async), Pydantic v2, SQLAlchemy 2.0 async with asyncpg, Alembic
- PostgreSQL 16 (extensions: pgcrypto, btree_gist, pg_trgm, citext), Redis 7 in production and CI (code must also work on Redis 6.2: no Redis-7-only commands or options)
- Background worker: ARQ (async) for jobs; a database-backed scheduler for deadlines
- httpx for outbound calls, structlog for logs, pytest + pytest-asyncio for tests, ruff + mypy for quality
- Docker and docker-compose for local run

HARD RULES
1. The source of truth for requirements is docs/guide/ (canonical modular requirements). Read the sections named in the task. Apply the decision policy above; never silently invent product rules.
2. Layering: routers (HTTP only) -> services (business rules, transactions) -> repositories (SQL). No business logic in routers. No SQL in services except through repositories.
3. Money is stored as integer paise (BIGINT). Never use floats for money. Currency is INR only.
4. All timestamps are timestamptz in UTC. Time must come from an injectable Clock so tests can move time.
5. No state in process memory. Anything shared (OTP, rate limits, sessions, realtime) lives in Redis or PostgreSQL. The app must run correctly with 2+ instances.
6. Every state change goes through a state-machine function that checks the allowed transition, locks the row (SELECT ... FOR UPDATE), writes an event row, and is idempotent.
7. Every endpoint that moves money or changes a job state accepts an Idempotency-Key header and is safe to retry.
8. Every external call (SMS, payment provider, AI) goes through an interface with a real adapter and a fake adapter. Default tests use fakes for external providers; explicitly gated staging contract tests use sandbox credentials. External calls never happen inside an open database transaction; use the transactional outbox pattern.
9. No promise without an engine: if a message or API says "will happen automatically", there must be a scheduled action, a handler and a test.
10. Never log secrets, OTPs, tokens, full phone numbers, or bank details. Mask phone numbers as +91XXXXXX1234 in logs.
11. All input is validated by Pydantic. All errors use the standard error envelope: {"error": {"code": "...", "message": "...", "details": {...}, "request_id": "..."}}.
12. Every admin action writes to the audit log with who, what, why (reason is mandatory for sensitive actions), before and after.
13. Write tests with the code. A task is not done until the applicable module gate passes, ruff and mypy are clean, and migrations apply cleanly on an empty database.

DEFINITION OF DONE FOR EVERY TASK
- Code, migrations, tests, and OpenAPI docs are complete.
- Happy path, failure paths, permission checks, and concurrency cases are tested.
- A short note is added to docs/CHANGELOG.md listing what was built.
- You list anything you could not finish or any assumption you made.

OUTPUT STYLE
Make small, reviewable commits. Show the file tree you changed. Do not leave TODOs for core behaviour; if something is intentionally deferred, say so explicitly at the end.

ENVIRONMENT NOTES (Arena sandbox; see docs/SANDBOX.md)
- No Docker. Start Postgres and Redis with: bash scripts/sandbox_services.sh start ; then: eval "$(bash scripts/sandbox_services.sh env)". Tests read DATABASE_URL and REDIS_URL from the environment and never need Docker.
- Python here is 3.11 and Redis is 6.2. Write code that runs on Python 3.11 and 3.12 and on Redis 6.2 and 7.
- apt-get is blocked. Only PyPI, npm and GitHub are reachable. Real SMS, payment and AI providers are NOT reachable: use fakes.
- Shell commands time out after 30 s by default: pass an explicit timeout (600 s or more) for tests, migrations and installs.
- The session branch is fixed (arena/...). Do not create or switch branches. Never push to main. Push often: only the repository is saved between sessions.
