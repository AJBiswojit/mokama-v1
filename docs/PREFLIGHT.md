# Arena preflight — V3.1

## 1. Baseline capability decision (historical evidence)

**WORKFLOW A approved as the development approach; current-session readiness NOT RUN.** Source: `docs/CAPABILITY_REPORT.md`, test dated 2026-12-07 UTC, repository `AJBiswojit/mokama-v1`, base commit `f401ccd6f51acdeb02e65c28d9242e6ebb3c49b8`, PR #1. This is supplied historical evidence, not a fresh execution or proof that PR #1 was merged.

| Check | Report result | Required action |
|---|---|---|
| Repo read, Python, venv, pytest, PyPI | PASS | Python 3.11.2 baseline; verify current interpreter |
| Docker | FAIL | Do not use Docker/testcontainers in Arena |
| PostgreSQL | PASS | Use npm embedded PostgreSQL 16.16 with contrib |
| Redis | PASS | Use redislite Redis 6.2.14; compatible code on Redis 7 |
| Git / PR | PARTIAL | Use assigned arena branch only; push/PR worked |
| Persistence / session duration | PARTIAL | Rebuild ephemeral services; push small commits |
| Usage limits | UNKNOWN | Do not assume quotas or session lifetime |
| GitHub Actions | PARTIAL | Metadata accessible; real run/log access unverified |
| Tools | PASS | Shell and process tools available |

Reported machine: Linux x86_64, 2 vCPU, ~3.9 GB RAM, ~20 GB free. PyPI, npm and GitHub reachable; Debian mirrors blocked despite sudo. Redis 7 source URLs reachable but compilation not tested. Do not repeat failed apt/Docker installation attempts.

## 2. Every new session — before implementation

Read the assigned prompt, master context, Part M, progress and handover. Inspect existing work. Produce plan and wait for owner approval before implementation or installing dependencies. Read-only checks may precede approval:

```bash
python3 --version
node --version
npm --version
git status --short
git branch --show-current
git rev-parse HEAD
gh --version
bash -n scripts/sandbox_services.sh
```

Confirm branch is the session-assigned `arena/...` branch; never create/switch branches or push to main. If capability PR #1 is not merged, preserve the supplied report and have owner review the docs integration; do not merge it automatically. Do not assume `/tmp`, home-directory files or `.venv` survive recycled sandboxes.

## 3. After plan approval — native services

```bash
bash scripts/sandbox_services.sh start
bash scripts/sandbox_services.sh status
eval "$(bash scripts/sandbox_services.sh env)"
bash scripts/sandbox_services.sh verify
```

Use explicit shell tool timeout (e.g. 600 seconds for installation/tests; reported default 30 s, max 1800 s). The script uses the report's pinned npm package `@embedded-postgres/linux-x64@16.16.0-beta.19`, `pgserver==0.1.4` **only for psql**, `redislite==6.2.912183`, `redis==8.2.0`. pgserver's bundled server lacks the required extensions; never substitute it. These are observed sandbox tool versions, not a complete application dependency lock. Use isolated venv and loopback only; no production credentials. Verify PostgreSQL major 16, Redis 6.2.14 (or explicitly approved compatible replacement), all four extensions in both databases, distinct dev/test DB URLs and Redis DB indices 0/1, and a Redis round trip. `verify` is a new script command; its execution in Arena remains required.

## 4. Prompt-specific gates

- Prompt 00: create app venv and application dependency lock, run smoke pytest and health/readiness checks. Install SQLAlchemy with `[asyncio]` to include greenlet. Test asyncpg/SQLAlchemy against the sandbox DB. Pin application dependencies based on compatibility tests, not blindly on the report's individual probe versions (SQLAlchemy 2.1.10, asyncpg 0.32.0, pytest 9.2.0, httpx 0.29.0).
- Prompt 02: migrate a fresh test DB; verify time-range exclusion, concurrent SKIP LOCKED, and restricted application role privileges (the historical report only tested date-range exclusion and a single SKIP LOCKED query as postgres). Never run permission tests solely as superuser. Ensure tests reject non-test DB targets; verify Redis namespace isolation. Test stop/restart without losing required database state.
- Every module: run implemented tests, lint and typing; record raw evidence and actual exit codes. Use 2 vCPU-aware concurrency. No fabricated passes; no SQLite substitution.
- CI: Python 3.11/3.12, PostgreSQL 16, Redis 7; require actual green checks before merging. Once workflow exists, test `gh pr checks` and `gh run view <run-id> --log`; unavailable logs are a documented limitation, not a passing check. Owner configures branch protection. Docker/MinIO, load, chaos, restore and real-provider tests belong to CI/staging or owner environment as applicable; do not mark them passed in Arena.

## 5. Evidence and blockers

Keep `CAPABILITY_REPORT.md` as the original historical record. Write current session command/output/exit code, service versions, branch/commit, readiness PASS/FAIL and blockers to `docs/HANDOVER.md` and relevant `docs/PROGRESS.md` entry. Do not overwrite the historical evidence. Stop on failed required readiness checks; fix within approved scope or ask owner to approve an alternative environment. Provider/legal gates remain unchanged. No assumptions about credits, persistence duration or live CI access.
