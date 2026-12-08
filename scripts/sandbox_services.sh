#!/usr/bin/env bash
# MoKama sandbox services without Docker.
# Starts PostgreSQL 16 (embedded build from npm) and Redis 6.2 (redislite from pip).
# Usage: bash scripts/sandbox_services.sh start | stop | status | env | verify
# Built from the commands that passed in docs/CAPABILITY_REPORT.md. If anything breaks, fix it and report the fix.
set -euo pipefail

PG_PKG="@embedded-postgres/linux-x64@16.16.0-beta.19"
PG_DIR="${PG_DIR:-/tmp/pg16-npm}"
PGDATA="${PGDATA:-/tmp/pg16-data}"
PGLOG="${PGLOG:-/tmp/pg16.log}"
PG_PORT="${PG_PORT:-5432}"
SVC_VENV="${SVC_VENV:-/tmp/svc_venv}"
REDIS_PORT="${REDIS_PORT:-6379}"
REDIS_PID=/tmp/redis-sandbox.pid
REDIS_LOG=/tmp/redis-sandbox.log
PG_BIN="$PG_DIR/package/native/bin"

install_pg() {
  if [ ! -x "$PG_BIN/postgres" ]; then
    mkdir -p "$PG_DIR"
    ( cd "$PG_DIR" && npm pack "$PG_PKG" >/dev/null && tar -xzf embedded-postgres-linux-x64-*.tgz && node package/scripts/hydrate-symlinks.js )
  fi
}

install_tools() {
  if [ ! -x "$SVC_VENV/bin/redis-server" ]; then
    python3 -m venv "$SVC_VENV"
    "$SVC_VENV/bin/pip" install -q pgserver==0.1.4 redislite==6.2.912183 redis==8.2.0
  fi
}

psql_bin() { find "$SVC_VENV" -path '*pginstall/bin/psql' | head -n 1; }

start_pg() {
  if [ ! -d "$PGDATA" ]; then
    "$PG_BIN/initdb" -D "$PGDATA" -U postgres --auth=trust --encoding=UTF8 --locale=C.UTF-8 >/dev/null
  fi
  if ! "$PG_BIN/pg_ctl" -D "$PGDATA" status >/dev/null 2>&1; then
    "$PG_BIN/pg_ctl" -D "$PGDATA" -l "$PGLOG" -o "-h 127.0.0.1 -p $PG_PORT -k /tmp" -w start >/dev/null
  fi
  local psql; psql="$(psql_bin)"
  for db in mokama_dev mokama_test; do
    if ! "$psql" -h 127.0.0.1 -p "$PG_PORT" -U postgres -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='$db'" | grep -q 1; then
      "$psql" -h 127.0.0.1 -p "$PG_PORT" -U postgres -d postgres -c "CREATE DATABASE $db" >/dev/null
    fi
  done
  echo "postgres: running on 127.0.0.1:$PG_PORT (databases: mokama_dev, mokama_test)"
}

start_redis() {
  if ! "$SVC_VENV/bin/redis-cli" -p "$REDIS_PORT" ping >/dev/null 2>&1; then
    "$SVC_VENV/bin/redis-server" --bind 127.0.0.1 --port "$REDIS_PORT" --daemonize yes \
      --dir /tmp --pidfile "$REDIS_PID" --logfile "$REDIS_LOG" --save "" --appendonly no >/dev/null
    sleep 0.5
  fi
  local reply; reply="$("$SVC_VENV/bin/redis-cli" -h 127.0.0.1 -p "$REDIS_PORT" ping)"
  [[ "$reply" == PONG ]] || { echo "Redis not ready" >&2; return 1; }
  echo "redis: $reply on 127.0.0.1:$REDIS_PORT"
}

verify_services() {
  local psql db version reply key
  psql="$(psql_bin)"
  [[ -x "$psql" ]]
  version="$("$psql" -h 127.0.0.1 -p "$PG_PORT" -U postgres -d postgres -Atc 'SHOW server_version_num')"
  [[ "$version" =~ ^16[0-9]{4}$ ]] || { echo "Expected PostgreSQL 16, got $version" >&2; return 1; }
  echo "PostgreSQL server_version_num=$version"
  for db in mokama_dev mokama_test; do
    "$psql" -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -p "$PG_PORT" -U postgres -d "$db" -c 'CREATE EXTENSION IF NOT EXISTS pgcrypto; CREATE EXTENSION IF NOT EXISTS btree_gist; CREATE EXTENSION IF NOT EXISTS pg_trgm; CREATE EXTENSION IF NOT EXISTS citext;' >/dev/null
    reply="$("$psql" -X -h 127.0.0.1 -p "$PG_PORT" -U postgres -d "$db" -Atc "SELECT count(*) FROM pg_extension WHERE extname IN ('pgcrypto','btree_gist','pg_trgm','citext')")"
    [[ "$reply" == 4 ]] || return 1
    echo "$db: four extensions present"
  done
  local -a cli=("$SVC_VENV/bin/redis-cli" -h 127.0.0.1 -p "$REDIS_PORT")
  version="$("${cli[@]}" INFO server | tr -d '\r' | grep '^redis_version:')"
  [[ "$version" == redis_version:6.2.14 ]] || { echo "Unexpected Redis: $version" >&2; return 1; }
  echo "$version"
  key="mokama:preflight:$$:$RANDOM"
  [[ "$("${cli[@]}" -n 1 SET "$key" ok EX 60)" == OK ]]
  [[ "$("${cli[@]}" -n 1 GET "$key")" == ok ]]
  [[ "$("${cli[@]}" -n 0 EXISTS "$key")" == 0 ]]
  "${cli[@]}" -n 1 DEL "$key" >/dev/null
  echo 'Redis round trip and DB isolation passed.'
}

case "${1:-start}" in
  start)  install_pg; install_tools; start_pg; start_redis ;;
  stop)   "$PG_BIN/pg_ctl" -D "$PGDATA" -m fast stop || true
          "$SVC_VENV/bin/redis-cli" -p "$REDIS_PORT" shutdown nosave || true ;;
  status) "$PG_BIN/pg_ctl" -D "$PGDATA" status || true
          "$SVC_VENV/bin/redis-cli" -p "$REDIS_PORT" ping || true ;;
  verify) verify_services ;;
  env)    echo "export DATABASE_URL=postgresql+asyncpg://postgres@127.0.0.1:$PG_PORT/mokama_test"
          echo "export DEV_DATABASE_URL=postgresql+asyncpg://postgres@127.0.0.1:$PG_PORT/mokama_dev"
          echo "export REDIS_URL=redis://127.0.0.1:$REDIS_PORT/1"
          echo "export DEV_REDIS_URL=redis://127.0.0.1:$REDIS_PORT/0" ;;
  *) echo "usage: $0 start|stop|status|env|verify"; exit 1 ;;
esac
