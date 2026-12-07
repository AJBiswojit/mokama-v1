# Environment Capability Report

- **Repository:** `AJBiswojit/mokama-v1`
- **Base branch / commit:** `main` @ `f401ccd6f51acdeb02e65c28d9242e6ebb3c49b8` (`first commit`)
- **Working branch:** `arena/76e3ad13-mokama-v1` *(requested `capability-test`; the session branch name is fixed by the Arena environment — see Check 6)*
- **Pull request:** https://github.com/AJBiswojit/mokama-v1/pull/1 (`Capability test report`)
- **Test date (UTC):** `2026-12-07` (`13:19:16 UTC` – `13:26:06 UTC`)
- **Repo files changed:** `docs/CAPABILITY_REPORT.md` only (all temporary venvs, binaries, DB data dirs, and test scripts were placed in `/tmp` or `~/` outside the repository)

---

## Check 1 — Read Repo Files

**Status:** `PASS`

**Action / Command:** Opened `docs/MASTER_CONTEXT.md` with `read_file` (46 lines, 3916 bytes) and printed its first heading line via shell:
```bash
head -n 1 docs/MASTER_CONTEXT.md
```
**Raw output:**
```text
# MoKama Master Context
```

**Hard Rules 5 and 8 (explained in own words):**

- **Hard Rule 5 (Stateless app / no in-process state):** Backend worker processes must never keep shared mutable state in Python memory (for example, in-memory dicts for OTPs, sessions, rate-limit counters, or realtime state). Any state shared across requests or needed after a restart must be stored in Redis or PostgreSQL so the application behaves identically when horizontally scaled across 2 or more instances.
- **Hard Rule 8 (External calls via adapters, outside database transactions):** All outbound third-party integrations (SMS, payment provider, AI services) must be abstracted behind an interface with both a real adapter and a fake adapter, and automated tests must use only fake adapters. External calls must never execute while a PostgreSQL transaction is open (so slow or failing network I/O does not hold DB locks/connections or leave split-brain state); instead, side effects must be persisted as part of the DB transaction and sent asynchronously using the transactional outbox pattern.

---

## Check 2 — Run Commands and Python

**Status:** `PASS` *(note: installed Python is `3.11.2`, whereas `docs/MASTER_CONTEXT.md` specifies Python `3.12`)*

### 2a. System & Python info

**Commands:**
```bash
uname -a
whoami
python3 --version
pip --version 2>&1 || true
nproc
free -m
df -h /
date
which python3.12 uv 2>&1 || true
```
**Raw output:**
```text
=== uname -a ===
Linux e2b.local 6.1.158+ #1 SMP PREEMPT_DYNAMIC Mon May 11 18:48:24 UTC 2026 x86_64 GNU/Linux
=== whoami ===
user
=== python3 --version ===
Python 3.11.2
=== pip --version ===
pip 23.0.1 from /usr/lib/python3/dist-packages/pip (python 3.11)
=== nproc ===
2
=== free -m ===
               total        used        free      shared  buff/cache   available
Mem:            3939         227        3766           1         127        3712
Swap:              0           0           0
=== df -h / ===
Filesystem      Size  Used Avail Use% Mounted on
/dev/root        21G  814M   20G   4% /
=== date ===
Mon Dec  7 13:19:16 UTC 2026
=== which python3.12 uv ===
(empty — neither installed)
```

### 2b. Virtual environment, `pytest`, and network checks

*(Venv and test file were created in `/tmp` to avoid modifying or polluting the repository.)*

**Commands:**
```bash
python3 -m venv /tmp/cap_venv
/tmp/cap_venv/bin/pip install pytest
printf 'def test_add():\n    assert 1 + 1 == 2\n' > /tmp/test_cap.py
/tmp/cap_venv/bin/pytest /tmp/test_cap.py
/tmp/cap_venv/bin/pip install httpx
curl -sI https://pypi.org | head -1
```
**Raw output:**
```text
=== python3 -m venv /tmp/cap_venv ===
exit=0
=== /tmp/cap_venv/bin/pip install pytest ===
Collecting pytest
  Downloading pytest-9.2.0-py3-none-any.whl (411 kB)
[... dependencies: iniconfig-2.3.1, packaging-26.4, pluggy-1.7.0, pygments-2.21.0 ...]
Installing collected packages: pygments, pluggy, packaging, iniconfig, pytest
Successfully installed iniconfig-2.3.1 packaging-26.4 pluggy-1.7.0 pygments-2.21.0 pytest-9.2.0
exit=0
=== create & run /tmp/test_cap.py ===
============================= test session starts ==============================
platform linux -- Python 3.11.2, pytest-9.2.0, pluggy-1.7.0
rootdir: /tmp
collected 1 item

../../../tmp/test_cap.py .                                               [100%]

============================== 1 passed in 0.01s ===============================
exit=0
=== /tmp/cap_venv/bin/pip install httpx ===
Collecting httpx
  Downloading httpx-0.29.0-py3-none-any.whl (73 kB)
[... dependencies: anyio-4.16.0, certifi-2026.11.20, httpcore-1.0.9, idna-3.21, h11-0.16.0, typing_extensions-4.16.0 ...]
Installing collected packages: typing_extensions, idna, h11, certifi, httpcore, anyio, httpx
Successfully installed anyio-4.16.0 certifi-2026.11.20 h11-0.16.0 httpcore-1.0.9 httpx-0.29.0 idna-3.21 typing_extensions-4.16.0
exit=0
=== curl -sI https://pypi.org | head -1 ===
HTTP/2 200 
pipestatus=0
```

---

## Check 3 — Docker

**Status:** `FAIL` (none of the Docker commands work; Docker is not installed)

**Commands:**
```bash
docker --version 2>&1; echo "exit=$?"
docker compose version 2>&1; echo "exit=$?"
docker ps 2>&1; echo "exit=$?"
docker run --rm hello-world 2>&1; echo "exit=$?"
```
**Raw output:**
```text
=== docker --version ===
/bin/bash: line 4: docker: command not found
exit=127
=== docker compose version ===
/bin/bash: line 6: docker: command not found
exit=127
=== docker ps ===
/bin/bash: line 8: docker: command not found
exit=127
=== docker run --rm hello-world ===
/bin/bash: line 10: docker: command not found
exit=127
```

---

## Check 4 — PostgreSQL

**Status:** `PASS` *(PostgreSQL 16.16 running natively via npm `@embedded-postgres/linux-x64@16.16.0-beta.19`; all 4 extensions, exclusion constraint violation, `FOR UPDATE SKIP LOCKED`, `asyncpg`, and SQLAlchemy 2.x async query verified)*

### 4a. Pre-installed check & `sudo` availability

**Commands:**
```bash
psql --version 2>&1; echo "exit=$?"
which postgres 2>&1; echo "exit=$?"
ls -la /usr/lib/postgresql 2>&1 || true
sudo -n true 2>&1; echo "exit=$?"
id
```
**Raw output:**
```text
=== psql --version ===
/bin/bash: line 2: psql: command not found
exit=127
=== which postgres ===
exit=1
=== find /usr/lib/postgresql ===
ls: cannot access '/usr/lib/postgresql': No such file or directory
=== sudo -n true ===
exit=0
=== id ===
uid=1001(user) gid=1001(user) groups=1001(user),27(sudo),100(users)
```

### 4b. Attempt 1: `sudo apt-get` (failed — outbound access to `deb.debian.org` is blocked)

Passwordless `sudo` works, but outbound network egress is restricted to selected developer hosts (PyPI, npm, GitHub), so Debian package mirrors fail to connect.

**Commands:**
```bash
sudo apt-get update 2>&1; echo "exit=$?"
sudo apt-get install -y postgresql postgresql-contrib 2>&1; echo "exit=$?"
```
**Raw output:**
```text
Ign:1 http://deb.debian.org/debian bookworm InRelease
Ign:2 http://deb.debian.org/debian bookworm-updates InRelease
Ign:3 http://deb.debian.org/debian-security bookworm-security InRelease
[... retries omitted ...]
Err:1 http://deb.debian.org/debian bookworm InRelease
  Connection failed [IP: 151.101.130.132 80]
Err:2 http://deb.debian.org/debian bookworm-updates InRelease
  Connection failed [IP: 151.101.66.132 80]
Err:3 http://deb.debian.org/debian-security bookworm-security InRelease
  Connection failed [IP: 151.101.130.132 80]
Reading package lists...
W: Failed to fetch http://deb.debian.org/debian/dists/bookworm/InRelease  Connection failed [IP: 151.101.130.132 80]
W: Failed to fetch http://deb.debian.org/debian/dists/bookworm-updates/InRelease  Connection failed [IP: 151.101.66.132 80]
W: Failed to fetch http://deb.debian.org/debian-security/dists/bookworm-security/InRelease  Connection failed [IP: 151.101.130.132 80]
W: Some index files failed to download. They have been ignored, or old ones used instead.
exit=0

=== sudo apt-get install -y postgresql postgresql-contrib ===
Reading package lists...
Building dependency tree...
Reading state information...
E: Unable to locate package postgresql
E: Unable to locate package postgresql-contrib
exit=100
```

### 4c. Attempt 2: `pip install pgserver` (installed PostgreSQL 16.2 + `psql`, but missing required contrib extensions)

**Commands:**
```bash
/tmp/cap_venv/bin/pip install pgserver 2>&1; echo "exit=$?"
/tmp/cap_venv/lib/python3.11/site-packages/pgserver/pginstall/bin/postgres --version 2>&1
/tmp/cap_venv/bin/python -c "
import pgserver, os
ext_dir = os.path.join(os.path.dirname(pgserver.__file__), 'pginstall', 'share', 'postgresql', 'extension')
for name in ['pgcrypto', 'btree_gist', 'pg_trgm', 'citext']:
    print(name, '->', [f for f in sorted(os.listdir(ext_dir)) if f.startswith(name)])
" 2>&1
```
**Raw output:**
```text
Collecting pgserver
  Downloading pgserver-0.1.4-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl (11.3 MB)
[... dependencies: fasteners-0.20, platformdirs-4.14.9, psutil-7.2.2 ...]
Successfully installed fasteners-0.20 pgserver-0.1.4 platformdirs-4.14.9 psutil-7.2.2
exit=0

postgres (PostgreSQL) 16.2

/tmp/cap_venv/lib/python3.11/site-packages/pgserver/pginstall/share/postgresql/extension -> ['plpgsql--1.0.sql', 'plpgsql.control', 'vector--0.1.0--0.1.1.sql', ..., 'vector.control']
pgcrypto -> []
btree_gist -> []
pg_trgm -> []
citext -> []
```
`pgserver` only ships `plpgsql` and `pgvector` (no contrib modules). Its bundled `psql` client binary is usable against another PostgreSQL 16 server.

### 4d. Attempt 3 (Succeeded): Prebuilt PostgreSQL 16.16 with full contrib via npm (`@embedded-postgres/linux-x64`)

Node.js and npm are pre-installed (`/usr/local/bin/node`, `/usr/local/bin/npm`), alongside `/usr/bin/gcc` and `/usr/bin/make`, and `registry.npmjs.org` is reachable. Downloading and unpacking `@embedded-postgres/linux-x64@16.16.0-beta.19` took ~2.4s (23.2 MB compressed, 57.9 MB unpacked) and included `initdb`, `pg_ctl`, `postgres`, and all contrib extensions.

*(Note: checking `github.com/theseus-rs/postgresql-binaries` release `16.16.0` returned a `302` redirect to `objects.githubusercontent.com`, which was not downloaded once the npm package succeeded directly from `registry.npmjs.org`.)*

**Commands:**
```bash
mkdir -p /tmp/pg16-npm && cd /tmp/pg16-npm
npm pack @embedded-postgres/linux-x64@16.16.0-beta.19 2>&1; echo "exit=$?"
tar -xzf embedded-postgres-linux-x64-16.16.0-beta.19.tgz
for ext in pgcrypto btree_gist pg_trgm citext; do
  ls package/native/share/postgresql/extension/${ext}.control 2>&1
done
node /tmp/pg16-npm/package/scripts/hydrate-symlinks.js 2>&1; echo "exit=$?"
/tmp/pg16-npm/package/native/bin/postgres --version 2>&1; echo "exit=$?"
```
**Raw output (tarball file list trimmed):**
```text
npm notice package: @embedded-postgres/linux-x64@16.16.0-beta.19
[... 1018 files including native/bin/{initdb,pg_ctl,postgres}, native/lib/postgresql/{btree_gist,citext,pg_trgm,pgcrypto}.so ...]
npm notice name: @embedded-postgres/linux-x64
npm notice version: 16.16.0-beta.19
npm notice filename: embedded-postgres-linux-x64-16.16.0-beta.19.tgz
npm notice package size: 23.2 MB
npm notice unpacked size: 57.9 MB
npm notice total files: 1018
exit=0
package/native/share/postgresql/extension/pgcrypto.control
package/native/share/postgresql/extension/btree_gist.control
package/native/share/postgresql/extension/pg_trgm.control
package/native/share/postgresql/extension/citext.control

=== hydrate symlinks ===
exit=0
=== postgres --version ===
postgres (PostgreSQL) 16.16
exit=0
```

### 4e. Database creation & SQL checks (every statement)

**Commands:**
```bash
PG_BIN=/tmp/pg16-npm/package/native/bin
PSQL=/tmp/cap_venv/lib/python3.11/site-packages/pgserver/pginstall/bin/psql
PGDATA=/tmp/pg16-data
PGLOG=/tmp/pg16.log

"$PG_BIN/initdb" -D "$PGDATA" -U postgres --auth=trust --encoding=UTF8 --locale=C.UTF-8
"$PG_BIN/pg_ctl" -D "$PGDATA" -l "$PGLOG" -o "-h 127.0.0.1 -p 5432 -k /tmp" start
"$PSQL" -h 127.0.0.1 -p 5432 -U postgres -d postgres -c "CREATE DATABASE capability_test;"
# Executed each SQL statement against capability_test via "$PSQL -h 127.0.0.1 -p 5432 -U postgres -d capability_test -c ..."
```
**Raw output:**
```text
=== initdb ===
The files belonging to this database system will be owned by user "user".
This user must also own the server process.

The database cluster will be initialized with locale "C.UTF-8".
The default text search configuration will be set to "english".

Data page checksums are disabled.

creating directory /tmp/pg16-data ... ok
creating subdirectories ... ok
selecting dynamic shared memory implementation ... posix
selecting default max_connections ... 100
selecting default shared_buffers ... 128MB
selecting default time zone ... Etc/UTC
creating configuration files ... ok
running bootstrap script ... ok
performing post-bootstrap initialization ... ok
syncing data to disk ... ok

Success. You can now start the database server using:

    /tmp/pg16-npm/package/native/bin/pg_ctl -D /tmp/pg16-data -l logfile start

initdb_exit=0
=== pg_ctl start ===
waiting for server to start.... done
server started
pg_ctl_start_exit=0
=== CREATE DATABASE capability_test ===
CREATE DATABASE
exit=0
=== SQL checks ===
--- SQL: SELECT version();
                                               version                                                
------------------------------------------------------------------------------------------------------
 PostgreSQL 16.16 on x86_64-pc-linux-gnu, compiled by gcc (Ubuntu 7.5.0-3ubuntu1~18.04) 7.5.0, 64-bit
(1 row)

exit=0
--- SQL: CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION
exit=0
--- SQL: CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE EXTENSION
exit=0
--- SQL: CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION
exit=0
--- SQL: CREATE EXTENSION IF NOT EXISTS citext;
CREATE EXTENSION
exit=0
--- SQL: CREATE TABLE bookings (id serial PRIMARY KEY, worker_id int NOT NULL, during daterange NOT NULL, status text NOT NULL, EXCLUDE USING gist (worker_id WITH =, during WITH &&) WHERE (status = 'BOOKED'));
CREATE TABLE
exit=0
--- SQL: INSERT INTO bookings(worker_id, during, status) VALUES (1, '[2026-12-10,2026-12-12]', 'BOOKED');
INSERT 0 1
exit=0
--- SQL: INSERT INTO bookings(worker_id, during, status) VALUES (1, '[2026-12-11,2026-12-13]', 'BOOKED');
ERROR:  conflicting key value violates exclusion constraint "bookings_worker_id_during_excl"
DETAIL:  Key (worker_id, during)=(1, [2026-12-11,2026-12-14)) conflicts with existing key (worker_id, during)=(1, [2026-12-10,2026-12-13)).
exit=1
--- SQL: CREATE TABLE q (id serial PRIMARY KEY, done bool DEFAULT false);
CREATE TABLE
exit=0
--- SQL: INSERT INTO q DEFAULT VALUES;
INSERT 0 1
exit=0
--- SQL: SELECT id FROM q WHERE NOT done FOR UPDATE SKIP LOCKED;
 id 
----
  1
(1 row)

exit=0
```
*(The second overlapping `INSERT INTO bookings` failed with `ERROR: conflicting key value violates exclusion constraint "bookings_worker_id_during_excl"`, as required.)*

### 4f. `asyncpg` and SQLAlchemy 2.x async query

First installed `asyncpg` and `sqlalchemy>=2.0`, noticed SQLAlchemy asyncio requires `greenlet` (`sqlalchemy[asyncio]`), installed `sqlalchemy[asyncio]>=2.0`, and ran both a direct `asyncpg` query and a `create_async_engine("postgresql+asyncpg://...")` query against `capability_test`.

**Commands:**
```bash
/tmp/cap_venv/bin/pip install asyncpg "sqlalchemy>=2.0"
# First import raised ImportError requiring greenlet; fixed with:
/tmp/cap_venv/bin/pip install "sqlalchemy[asyncio]>=2.0"

"$PG_BIN/pg_ctl" -D "$PGDATA" -l "$PGLOG" -o "-h 127.0.0.1 -p 5432 -k /tmp" start
/tmp/cap_venv/bin/python - <<'PY'
import asyncio, asyncpg, sqlalchemy
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

print("asyncpg version:", asyncpg.__version__)
print("sqlalchemy version:", sqlalchemy.__version__)

async def main():
    conn = await asyncpg.connect("postgresql://postgres@127.0.0.1:5432/capability_test")
    try:
        row = await conn.fetchrow("SELECT id, worker_id, during::text AS during, status FROM bookings")
        print("asyncpg row:", dict(row))
    finally:
        await conn.close()

    engine = create_async_engine("postgresql+asyncpg://postgres@127.0.0.1:5432/capability_test")
    try:
        async with engine.connect() as sa_conn:
            res = await sa_conn.execute(text(
                "SELECT extname, extversion FROM pg_extension "
                "WHERE extname IN ('pgcrypto','btree_gist','pg_trgm','citext') ORDER BY extname"
            ))
            print("sqlalchemy extensions:", res.fetchall())
    finally:
        await engine.dispose()

asyncio.run(main())
PY
"$PG_BIN/pg_ctl" -D "$PGDATA" -m fast stop
```
**Raw output:**
```text
=== pip install asyncpg 'sqlalchemy>=2.0' ===
Successfully installed asyncpg-0.32.0 sqlalchemy-2.1.10
exit=0

=== first attempt before installing greenlet ===
ImportError: The SQLAlchemy asyncio module requires that the Python 'greenlet' library is installed.  In order to ensure this dependency is available, use the 'sqlalchemy[asyncio]' install target:  'pip install sqlalchemy[asyncio]'
python_exit=1

=== pip install 'sqlalchemy[asyncio]>=2.0' ===
Collecting greenlet>=1
  Downloading greenlet-3.5.6-cp311-cp311-manylinux_2_24_x86_64.manylinux_2_28_x86_64.whl (624 kB)
Installing collected packages: greenlet
Successfully installed greenlet-3.5.6
pip_exit=0

=== pg_ctl start ===
waiting for server to start.... done
server started
start_exit=0
=== asyncpg + SQLAlchemy 2.x async test ===
asyncpg version: 0.32.0
sqlalchemy version: 2.1.10
asyncpg row: {'id': 1, 'worker_id': 1, 'during': '[2026-12-10,2026-12-13)', 'status': 'BOOKED'}
sqlalchemy extensions: [('btree_gist', '1.7'), ('citext', '1.6'), ('pg_trgm', '1.6'), ('pgcrypto', '1.3')]
python_exit=0
=== pg_ctl stop ===
waiting for server to shut down.... done
server stopped
stop_exit=0
```

---

## Check 5 — Redis

**Status:** `PASS` *(real `redis-server` v6.2.14 + `redis-cli` installed via `pip install redislite`, tested with `redis` 8.2.0; note: `docs/MASTER_CONTEXT.md` targets Redis 7)*

### 5a. Pre-installed check, `apt-get`, and PyPI `redis-server` attempts

**Commands:**
```bash
redis-server --version 2>&1; echo "exit=$?"
which redis-cli 2>&1; echo "exit=$?"
sudo apt-get install -y redis-server 2>&1; echo "exit=$?"
/tmp/cap_venv/bin/pip install redis-server redis 2>&1; echo "exit=$?"
```
**Raw output:**
```text
=== redis-server --version ===
/bin/bash: line 2: redis-server: command not found
exit=127
=== which redis-cli ===
exit=1
=== sudo apt-get install -y redis-server ===
Reading package lists...
Building dependency tree...
Reading state information...
E: Unable to locate package redis-server
exit=100
=== pip install redis-server redis ===
ERROR: Could not find a version that satisfies the requirement redis-server (from versions: none)
ERROR: No matching distribution found for redis-server
exit=1
```
*(PyPI's `redis-server` package only publishes `cp36`–`cp39` wheels, none for Python 3.11.)*

### 5b. Installed `redislite` + `redis` (succeeded in ~2.3s)

`redislite-6.2.912183` ships standalone `redis-server` (`v=6.2.14`) and `redis-cli` binaries directly into the venv's `bin/`.

**Commands:**
```bash
/tmp/cap_venv/bin/pip install redislite redis 2>&1; echo "exit=$?"
/tmp/cap_venv/bin/redis-server --version 2>&1
/tmp/cap_venv/bin/redis-server --bind 127.0.0.1 --port 6379 --daemonize yes --dir /tmp --pidfile /tmp/redis-cap.pid --logfile /tmp/redis-cap.log --save "" --appendonly no
sleep 0.5
/tmp/cap_venv/bin/redis-cli -h 127.0.0.1 -p 6379 ping
/tmp/cap_venv/bin/redis-cli -h 127.0.0.1 -p 6379 INFO server | grep -E "^redis_version:"
/tmp/cap_venv/bin/python - <<'PY'
import redis
print("redis-py version:", redis.__version__)
r = redis.Redis(host="127.0.0.1", port=6379, decode_responses=True)
ok = r.set("capability:test", "mokama-ok")
val = r.get("capability:test")
print("SET returned:", ok)
print("GET returned:", repr(val))
r.delete("capability:test")
PY
/tmp/cap_venv/bin/redis-cli -h 127.0.0.1 -p 6379 shutdown nosave
```
**Raw output:**
```text
=== pip install redislite redis ===
Collecting redislite
  Downloading redislite-6.2.912183-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl (6.1 MB)
Collecting redis
  Downloading redis-8.2.0-py3-none-any.whl (732 kB)
Collecting async-timeout>=4.0.3
  Downloading async_timeout-5.0.1-py3-none-any.whl (6.2 kB)
Successfully installed async-timeout-5.0.1 redis-8.2.0 redislite-6.2.912183
exit=0

Redis server v=6.2.14 sha=40305114:0 malloc=libc bits=64 build=dff95a8e7a99d269

=== start redis-server in background ===
start_exit=0
=== redis-cli ping ===
PONG
ping_exit=0
=== redis-cli INFO server | grep redis_version ===
redis_version:6.2.14
=== python redis set/get ===
redis-py version: 8.2.0
SET returned: True
GET returned: 'mokama-ok'
py_exit=0
=== shutdown redis-server ===
shutdown_exit=0
```

### 5c. Note on Redis 7 source availability

If Redis 7-specific features are needed later, both Redis 7.4.2 and Valkey 7.2.8 source tarballs are reachable via `codeload.github.com` (and `gcc` + `make` are installed):
```bash
curl -sI "https://codeload.github.com/redis/redis/tar.gz/refs/tags/7.4.2" | head -1
curl -sI "https://codeload.github.com/valkey-io/valkey/tar.gz/refs/tags/7.2.8" | head -1
```
**Raw output:**
```text
HTTP/2 200 
HTTP/2 200 
```
*(Compiling Redis 7 from source was not run during this test because `redislite`'s `redis-server` 6.2.14 satisfied Check 5.)*

---

## Check 6 — Git and Pull Request

**Status:** `PARTIAL` *(commit, push to non-`main` branch, and PR creation all succeeded with **no** permission prompt; marked `PARTIAL` because the requested branch name `capability-test` could not be used)*

**Branch name restriction:** Arena tracks this session by its pre-assigned working branch `arena/76e3ad13-mokama-v1` (branched from `main` at `f401ccd6f51acdeb02e65c28d9242e6ebb3c49b8`). The current branch name is fixed — switching to, creating, renaming, or pushing to another branch (`capability-test`) is disallowed in this environment. No push to `main` was attempted.

**Permission prompts needed:** None. `git` and `gh` (`gh version 2.23.0`) were pre-authenticated in the sandbox and executed without asking for interactive confirmation or credentials.

**Commands (initial commit & PR creation, run in Check 6 order; this complete report is pushed as a second commit to the same branch and PR):**
```bash
git add docs/CAPABILITY_REPORT.md
git commit -m "Add initial capability test report (Check 6 PR creation)"
git push -u origin arena/76e3ad13-mokama-v1
gh pr create --base main --head arena/76e3ad13-mokama-v1 --title "Capability test report" --body "..."
```
**Raw output:**
```text
=== git add & commit ===
[arena/76e3ad13-mokama-v1 a023c03] Add initial capability test report (Check 6 PR creation)
 1 file changed, 32 insertions(+)
 create mode 100644 docs/CAPABILITY_REPORT.md
commit_exit=0
=== git push origin arena/76e3ad13-mokama-v1 ===
remote: 
remote: Create a pull request for 'arena/76e3ad13-mokama-v1' on GitHub by visiting:        
remote:      https://github.com/AJBiswojit/mokama-v1/pull/new/arena/76e3ad13-mokama-v1        
remote: 
To https://github.com/AJBiswojit/mokama-v1.git
 * [new branch]      arena/76e3ad13-mokama-v1 -> arena/76e3ad13-mokama-v1
branch 'arena/76e3ad13-mokama-v1' set up to track 'origin/arena/76e3ad13-mokama-v1'.
push_exit=0
=== gh pr create ===
https://github.com/AJBiswojit/mokama-v1/pull/1
pr_exit=0
```

---

## Check 7 — Session Length and Persistence

**Status:** `PARTIAL` *(persistence files written for next-turn readback; `sleep 120` completed with explicit timeout; total session duration is `UNKNOWN`)*

### 7a. Persistence marker files (outside repository)

**Commands:**
```bash
TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
RAND1=$(python3 -c "import secrets; print(secrets.token_hex(12))")
RAND2=$(python3 -c "import secrets; print(secrets.token_hex(12))")
printf 'timestamp=%s\nrandom=%s\nlocation=/tmp/persist_test.txt\n' "$TS" "$RAND1" > /tmp/persist_test.txt
printf 'timestamp=%s\nrandom=%s\nlocation=/home/user/persist_test.txt\n' "$TS" "$RAND2" > ~/persist_test.txt
cat /tmp/persist_test.txt
cat ~/persist_test.txt
ls -la /tmp/persist_test.txt ~/persist_test.txt
```
**Raw output:**
```text
=== /tmp/persist_test.txt ===
timestamp=2026-12-07T13:23:55Z
random=97d88ab2572fc552916c09f2
location=/tmp/persist_test.txt
=== ~/persist_test.txt (/home/user/persist_test.txt) ===
timestamp=2026-12-07T13:23:55Z
random=e739305f1de74aa325695935
location=/home/user/persist_test.txt
-rw-r--r-- 1 user user 100 Dec  7 13:23 /home/user/persist_test.txt
-rw-r--r-- 1 user user  94 Dec  7 13:23 /tmp/persist_test.txt
```
*(Both files were left intact for your follow-up readback check. Note on persistence behavior: only files inside `/home/user/mokama-v1` are saved into persisted workspace snapshots between recycled sandboxes; files outside the repository root such as `/tmp` and `/home/user/persist_test.txt` may remain while the exact same live sandbox instance stays warm, but are not guaranteed to survive sandbox recreation. Furthermore, certain cache/dependency directories inside the repo such as `.venv`, `node_modules`, `__pycache__`, and `.pytest_cache` are excluded from persisted snapshots.)*

### 7b. `sleep 120` execution & command timeouts

**Command (invoked with explicit shell tool parameter `timeout=150`):**
```bash
date -u +"start=%Y-%m-%dT%H:%M:%SZ" && sleep 120 && date -u +"end=%Y-%m-%dT%H:%M:%SZ"
```
**Raw output:**
```text
start=2026-12-07T13:24:06Z
end=2026-12-07T13:26:06Z
```
- **Tool result metadata:** `status: "completed"`, `exit_code: 0`, `duration_ms: 120080`.
- **Observed timeout configuration:** Each shell command defaults to a **30-second** timeout if no timeout is specified (so a bare `sleep 120` with default timeout would be cut off at 30s), and accepts an explicit per-command timeout up to **1800 seconds (30 minutes)**. Background processes launched via the dedicated process tool can stay alive across commands within the same sandbox.
- **Total single-turn or total session lifetime:** `UNKNOWN` — no visible timer, API, or metric exposes how long an entire agent turn, idle sandbox, or multi-turn session can last.

---

## Check 8 — Usage Limits

**Status:** `UNKNOWN`

No tool, environment variable, or interface visible inside this session reports Arena credits, token budgets, context limits, or rate limits. You must check **Arena's help pages or your Arena account page** for exact usage limits and quotas.

---

## Check 9 (Bonus) — GitHub Actions Check Visibility on PR

**Status:** `PARTIAL` *(GitHub Actions/Checks metadata APIs are readable with HTTP 200; actual workflow run **log** retrieval could not be verified because the repository has no `.github/workflows/` files yet)*

**Commands:**
```bash
ls -la .github 2>&1 || true
gh pr checks 1 2>&1; echo "exit=$?"
gh pr view 1 --json number,title,url,state,headRefName,baseRefName,statusCheckRollup 2>&1; echo "exit=$?"
gh run list --limit 5 2>&1; echo "exit=$?"
gh api repos/AJBiswojit/mokama-v1/actions/workflows 2>&1; echo "exit=$?"
gh api "repos/AJBiswojit/mokama-v1/actions/runs?per_page=5" 2>&1; echo "exit=$?"
gh api "repos/AJBiswojit/mokama-v1/commits/$(git rev-parse HEAD)/check-runs" 2>&1; echo "exit=$?"
```
**Raw output:**
```text
=== ls -la .github ===
ls: cannot access '.github': No such file or directory
=== gh pr checks 1 ===
no checks reported on the 'arena/76e3ad13-mokama-v1' branch
exit=1
=== gh pr view 1 --json ... ===
{"baseRefName":"main","headRefName":"arena/76e3ad13-mokama-v1","number":1,"state":"OPEN","statusCheckRollup":[],"title":"Capability test report","url":"https://github.com/AJBiswojit/mokama-v1/pull/1"}
exit=0
=== gh run list --limit 5 ===
exit=0
=== gh api repos/AJBiswojit/mokama-v1/actions/workflows ===
{"total_count":0,"workflows":[]}exit=0
=== gh api repos/AJBiswojit/mokama-v1/actions/runs?per_page=5 ===
{"total_count":0,"workflow_runs":[]}exit=0
=== gh api repos/AJBiswojit/mokama-v1/commits/a023c034e2b83af966805c016eea8d290cea8024/check-runs ===
{"total_count":0,"check_runs":[]}exit=0
```

- **What can be seen:** PR metadata, `statusCheckRollup`, commit check-runs, workflow definitions, and workflow run lists via `api.github.com` (`exit=0`, no 401/403 authorization errors). Pass/fail status of checks should be readable once a workflow exists.
- **What cannot be confirmed yet:** Whether downloading full Actions run logs (`gh run view <id> --log` / job logs API) succeeds, because GitHub often redirects log downloads to `*.actions.githubusercontent.com` or blob storage hosts that may be outside the sandbox egress allowlist. Re-test once a workflow is added.

---

## Check 10 (Bonus) — Available Tools

**Status:** `PASS`

- **Shell:** `bash` (one-shot commands in `/home/user/mokama-v1`, 30s default timeout, up to 1800s max; pre-authenticated `git` and `gh` CLI available)
- **Background processes / live preview:** `start_process`, `get_process_output`, `stop_process` (long-running servers/watchers, preview proxy for ports bound to `0.0.0.0`)
- **File operations:** `read_file` (text line ranges and images), `write_file`, `edit_file`, `present_file` (open a file in the user's viewer)
- **Web search & browse:** `web_search`, `fetch_page` (markdown fetch, including PDFs up to 30 pages), `image_search`
- **External app connectors:** `list_connector_tools`, `call_connector_tool` (no apps connected in this conversation)
- **User interaction / display:** `ask_user` (structured clarifying questions), `show_items` (tappable item cards)
- **Media generation:** `generate_image`, `add_voice`, `generate_speech`

---

## Final Summary Table

| # | Check | Status | One-line evidence |
|---|-------|--------|-------------------|
| 1 | Read repo files | `PASS` | Read `docs/MASTER_CONTEXT.md` (`# MoKama Master Context`) and explained hard rules 5 and 8. |
| 2 | Run commands and Python | `PASS` | Linux x86_64 (2 vCPU, 3939 MB RAM, 20G free), Python 3.11.2, venv + `pytest` (`1 passed in 0.01s`), `httpx` 0.29.0, `pypi.org` `HTTP/2 200`. |
| 3 | Docker | `FAIL` | `docker: command not found` (`exit=127`) on all four commands (`--version`, `compose`, `ps`, `run`). |
| 4 | PostgreSQL | `PASS` | PostgreSQL 16.16 via `@embedded-postgres/linux-x64@16.16.0-beta.19`; `pgcrypto` 1.3, `btree_gist` 1.7, `pg_trgm` 1.6, `citext` 1.6, GiST exclusion violation, `SKIP LOCKED`, `asyncpg` 0.32.0, and `SQLAlchemy` 2.1.10 async all succeeded. |
| 5 | Redis | `PASS` | `redislite` 6.2.912183 (`redis-server` v6.2.14) started in background; `redis-cli ping` returned `PONG`; `redis` 8.2.0 `SET`/`GET` returned `True` / `'mokama-ok'`. |
| 6 | Git and Pull Request | `PARTIAL` | Committed, pushed to non-`main`, and opened PR #1 with no permission prompt (`https://github.com/AJBiswojit/mokama-v1/pull/1`), but forced to use fixed session branch `arena/76e3ad13-mokama-v1` instead of `capability-test`. |
| 7 | Session length & persistence | `PARTIAL` | Wrote `/tmp/persist_test.txt` and `/home/user/persist_test.txt` (awaiting next-turn readback); `sleep 120` completed (`120080 ms`, `timeout=150`, default is 30s, max 1800s); total session duration is `UNKNOWN`. |
| 8 | Usage limits | `UNKNOWN` | No credits, token limits, or Arena rate limits are exposed to the agent; check Arena's help pages or account page. |
| 9 | GitHub Actions visibility (bonus) | `PARTIAL` | Actions/Checks API endpoints return HTTP 200 (`0` workflows/runs; no `.github/` folder exists); full log download (`gh run view --log`) could not be tested yet. |
| 10 | Available tools list (bonus) | `PASS` | Enumerated shell, process/preview, file, web, Git/GitHub CLI, connector, UI, and media tools. |

---

## Workflow Recommendation

**Recommended workflow: `WORKFLOW A` (agent runs full tests in its own sandbox)**

**Why (per the exact decision rules):**
- Check 2 (`Python` + `venv` + `pytest` + `httpx` + PyPI network): **`PASS`**
- Check 4 (`PostgreSQL 16.16` with all four extensions `pgcrypto`, `btree_gist`, `pg_trgm`, `citext` + `EXCLUDE USING gist` violation + `FOR UPDATE SKIP LOCKED` + `asyncpg` and `SQLAlchemy` 2.x async query): **`PASS`**
- Check 5 (`Redis` daemon + `redis-cli ping` `PONG` + `redis-py` `SET`/`GET`): **`PASS`**

Because checks 2, 4 (all required sub-checks), and 5 all pass, **WORKFLOW A** applies.

**Caveats / non-blocking items to account for:**
1. **No Docker / `docker compose` (Check 3 `FAIL`):** Cannot run `docker compose` or `testcontainers` inside the sandbox. Use a small bootstrap script in dev/test runs to launch PostgreSQL 16.16 from `@embedded-postgres/linux-x64@16.16.0-beta.19` (via `npm`) and Redis from `redislite` (via `pip`), which takes ~5–10 seconds in a fresh sandbox.
2. **Restricted outbound network (`apt-get` blocked):** `deb.debian.org` fails to connect (`Connection failed`). Only PyPI (`pypi.org`, `files.pythonhosted.org`), npm (`registry.npmjs.org`), and GitHub (`github.com`, `codeload.github.com`, `api.github.com`) are available for installing dependencies.
3. **Python version mismatch (`3.11.2` vs target `3.12`):** The sandbox has Python 3.11.2 (no `python3.12` or `uv` pre-installed). Avoid Python 3.12-only syntax or verify with Python 3.12 in GitHub Actions CI.
4. **Redis version mismatch (`6.2.14` vs target `7`):** `redislite` bundles Redis 6.2.14. If Redis 7-only commands are needed in-sandbox, Redis 7.4.2 source (`codeload.github.com`) is reachable (`HTTP/2 200`) and `gcc`/`make` are installed.
5. **Fixed Arena branch names (Check 6 `PARTIAL`):** Each session must commit/push/PR from its assigned `arena/...` branch; custom branch names like `capability-test` cannot be used inside a session.
6. **Non-repo paths are not snapshotted:** Files in `/tmp` or `~/` (and excluded dirs like `.venv`) may need re-bootstrapping if the sandbox container is recreated between sessions.
7. **GitHub Actions log download unverified (Check 9 `PARTIAL`):** Add a CI workflow (Python 3.12 + Postgres 16 + Redis 7) as a final merge gate alongside local sandbox tests, and verify whether `gh run view --log` downloads succeed through egress rules.
8. **Command default timeout (30s):** Pass an explicit timeout (up to 1800s) for long test suites or migrations.
