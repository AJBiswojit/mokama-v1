#!/usr/bin/env bash
# MoKama sandbox services without Docker.
# Starts PostgreSQL 16 (embedded build from npm) and Redis 6.2 (redislite from pip).
# Usage: bash scripts/sandbox_services.sh start | stop | status | env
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
    "$SVC_VENV/bin/pip" install -q pgserver redislite redis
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

case "${1:-start}" in
  start)  install_pg; install_tools; start_pg; start_redis ;;
  stop)   "$PG_BIN/pg_ctl" -D "$PGDATA" -m fast stop || true
          "$SVC_VENV/bin/redis-cli" -p "$REDIS_PORT" shutdown nosave || true ;;
  status) "$PG_BIN/pg_ctl" -D "$PGDATA" status || true
          "$SVC_VENV/bin/redis-cli" -p "$REDIS_PORT" ping || true ;;
  env)    echo "export DATABASE_URL=postgresql+asyncpg://postgres@127.0.0.1:$PG_PORT/mokama_test"
          echo "export DEV_DATABASE_URL=postgresql+asyncpg://postgres@127.0.0.1:$PG_PORT/mokama_dev"
          echo "export REDIS_URL=redis://127.0.0.1:$REDIS_PORT/1"
          echo "export DEV_REDIS_URL=redis://127.0.0.1:$REDIS_PORT/0" ;;
  *) echo "usage: $0 start|stop|status|env"; exit 1 ;;
esac
