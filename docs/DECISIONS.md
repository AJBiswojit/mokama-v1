# Decisions and assumptions

- 2026-12-07: Build environment is the Arena sandbox (Workflow A). Evidence: docs/CAPABILITY_REPORT.md.
- 2026-12-07: Python target is 3.11+ (3.12 in CI and production) because the sandbox has 3.11.2.
- 2026-12-07: Code must work on Redis 6.2 and 7 (sandbox has 6.2.14).
- 2026-12-07: No Docker in the sandbox: tests read DATABASE_URL and REDIS_URL; services start with scripts/sandbox_services.sh.
- 2026-12-07: Storage has two adapters (S3 and local filesystem); tests use local filesystem.
- 2026-12-07: Escrow design is kept; real payment provider is chosen after the build; mock provider first.

(Add every new assumption below.)


## V3 proposed baseline
See V3_CHANGE_SUMMARY.md and Part M. Owner approval pending; no real payment or launch authorization implied. Record any owner-approved departure here and update canonical guide/tests together.
