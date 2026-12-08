-- MoKama required PostgreSQL extensions (Part C2 / Part M2).
-- Applied by the postgres:16 image on first cluster initialisation.
-- The sandbox equivalent is `bash scripts/sandbox_services.sh verify`.
CREATE EXTENSION IF NOT EXISTS pgcrypto;   -- gen_random_uuid()
CREATE EXTENSION IF NOT EXISTS btree_gist; -- EXCLUDE constraints on (worker_id, tstzrange)
CREATE EXTENSION IF NOT EXISTS pg_trgm;    -- fuzzy search on names/trades
CREATE EXTENSION IF NOT EXISTS citext;     -- case-insensitive identifiers/emails
