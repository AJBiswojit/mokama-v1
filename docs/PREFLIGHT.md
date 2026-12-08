# Preflight — before Prompt 00

Status: NOT RUN. The actual CAPABILITY_REPORT.md was absent from the supplied V2 ZIP. Obtain it from the earlier PR or run the following in Arena and record raw output, dates and versions. Never manufacture evidence.

- Verify Python 3.11, Node/npm, git, gh and branch permissions; no Docker/apt assumed.
- Inspect scripts/sandbox_services.sh; run bash -n, then start and status. Confirm services bound to loopback only.
- Record exact PostgreSQL server/client, Redis and pgserver/redislite/redis Python package versions. Pin successfully verified versions in a sandbox lock file before claiming reproducibility. Verify pgcrypto, btree_gist, pg_trgm, citext in isolated test DB.
- Test both development and test DB connections, restricted app-role grants (after Prompt 02), test Redis DB isolation, startup restart and stop.
- Check GitHub CI can run PostgreSQL 16, Redis 7, Python 3.11/3.12 and MinIO; protect main and require review/CI where available.
- Capture command, exit code and output in CAPABILITY_REPORT.md. If blocked, describe actual reason and do not mark success. Owner can approve an alternate environment without changing business contracts.
