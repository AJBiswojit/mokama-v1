#!/usr/bin/env bash
# Create a credentialed, non-owner runtime login on first local Postgres init.
# Alembic migrations (run separately by the database owner) grant table-level DML.
set -euo pipefail

: "${APP_DB_PASSWORD:?APP_DB_PASSWORD must be set for the mokama_app runtime role}"

psql --set=ON_ERROR_STOP=1 \
  --username "${POSTGRES_USER}" \
  --dbname "${POSTGRES_DB}" \
  --set=app_password="${APP_DB_PASSWORD}" <<'SQL'
SELECT format(
    'CREATE ROLE mokama_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
    'NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD %L',
    :'app_password'
)
WHERE NOT EXISTS (
    SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'mokama_app'
)
\gexec
SQL
