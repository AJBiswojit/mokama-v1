# Working in the Arena sandbox

Based on the capability test of 7 Dec 2026 (raw evidence: docs/CAPABILITY_REPORT.md).

## What exists
- Linux x86_64, 2 vCPU, about 3.9 GB RAM, about 20 GB disk, passwordless sudo.
- Python 3.11.2 (no 3.12, no uv). Node and npm are installed. gcc and make are installed.
- PyPI, npm and GitHub are reachable. apt-get does NOT work.
- git and gh are logged in. Push and pull requests work with no prompts.

## What does not exist
- Docker and docker compose.
- Redis 7 (Redis 6.2 is available through redislite).
- Real SMS, payment and AI providers are not approved for sandbox testing; their connectivity was not verified.

## Services without Docker
- bash scripts/sandbox_services.sh start   : PostgreSQL 16.16 (embedded, via npm) and Redis 6.2 (via pip). Creates databases mokama_dev and mokama_test.
- eval "$(bash scripts/sandbox_services.sh env)"   : sets DATABASE_URL, DEV_DATABASE_URL, REDIS_URL.
- bash scripts/sandbox_services.sh status | stop | verify
- First start downloads dependencies; actual duration varies. Services live in /tmp and may need to be started again in a new session.

## Rules
1. Tests never need Docker. They read DATABASE_URL and REDIS_URL.
2. Tests use real PostgreSQL (not SQLite): the schema depends on exclusion constraints, partial indexes and SKIP LOCKED.
3. Code must run on Python 3.11 and 3.12, and on Redis 6.2 and 7.
4. Pass explicit timeouts for long commands.
5. Load tests, chaos tests, restore drills and real-provider tests are written here but run on the owner's machine or staging.
6. Never put secrets or real data in the sandbox.
