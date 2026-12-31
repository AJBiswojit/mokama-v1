"""AI private text-to-speech audio cache (Prompt 19, Batch 19C-2, owner decision D-19-M).

Adds one table, ``ai_tts_audio``: an index of private synthesized audio objects.

- Audio bytes live in private object storage under a random ``final/<64 hex>`` key. This table
  holds only the key, a keyed digest (never the text), the authorised account, the source
  identity and the voice parameters. No raw text and no audio is stored here.
- ``expires_at`` is an explicit, immutable instant at most 30 days after creation. A cache hit
  never changes it, so access and retention cannot be extended by use.
- Rows move ``pending`` -> ``active`` on success, or ``-> invalidated`` on expiry, withdrawal,
  source loss or failure. Physical deletion is tracked in ``deletion_state`` and completed only
  after the object is confirmed gone. The row remains as minimal metadata.
- At most one live (pending or active) row per cache digest.
- ``mokama_app`` may SELECT and INSERT, and UPDATE only the lifecycle columns. Identity and expiry
  columns are refused by trigger. DELETE is refused for everyone, so evidence rows are never
  silently removed.

Downgrade refuses while any row exists, so no cache history is discarded silently.

Single linear head on top of ``0013_ai_module``. No merged migration is modified.
"""

from __future__ import annotations

from alembic import op

revision = "0014_ai_tts_audio"
down_revision = "0013_ai_module"
branch_labels = None
depends_on = None


_IDENTITY_COLUMNS = (
    "id",
    "account_id",
    "source_kind",
    "source_id",
    "cache_digest",
    "storage_key",
    "created_at",
    "expires_at",
    "locale",
    "provider_language",
    "speaker",
    "model",
    "sample_rate_hz",
    "template_version",
    "characters",
)


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE public.ai_tts_audio (
            id uuid PRIMARY KEY,
            account_id uuid NOT NULL
                REFERENCES public.users(id) ON DELETE RESTRICT,
            source_kind text NOT NULL CHECK (source_kind IN ('notification')),
            source_id uuid NOT NULL,
            cache_digest char(64) NOT NULL CHECK (cache_digest ~ '^[0-9a-f]{64}$'),
            storage_key text NOT NULL UNIQUE
                CHECK (storage_key ~ '^final/[0-9a-f]{64}$'),
            status text NOT NULL CHECK (status IN ('pending', 'active', 'invalidated')),
            locale text NOT NULL CHECK (locale IN ('en', 'hi', 'or')),
            provider_language text NOT NULL
                CHECK (provider_language IN ('en-IN', 'hi-IN', 'od-IN')),
            speaker text NOT NULL CHECK (speaker = 'shubh'),
            model text NOT NULL CHECK (model = 'bulbul:v3'),
            sample_rate_hz integer NOT NULL CHECK (sample_rate_hz = 22050),
            template_version smallint NOT NULL CHECK (template_version > 0),
            characters integer NOT NULL CHECK (characters BETWEEN 1 AND 2500),
            byte_size integer CHECK (byte_size IS NULL OR byte_size > 0),
            created_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL,
            invalidated_at timestamptz,
            invalidation_reason text CHECK (
                invalidation_reason IS NULL OR invalidation_reason IN (
                    'expired', 'consent_withdrawn', 'source_unavailable',
                    'authorization_revoked', 'account_erasure', 'policy_changed',
                    'generation_failed', 'orphaned'
                )
            ),
            deletion_state text NOT NULL DEFAULT 'pending'
                CHECK (deletion_state IN ('pending', 'deleted')),
            deleted_at timestamptz,
            deletion_attempts integer NOT NULL DEFAULT 0 CHECK (deletion_attempts >= 0),
            next_attempt_at timestamptz,
            lease_token uuid,
            lease_expires_at timestamptz,
            last_error text CHECK (last_error IS NULL OR length(last_error) <= 64),
            updated_at timestamptz NOT NULL,
            CONSTRAINT ai_tts_expiry_window CHECK (
                expires_at > created_at
                AND expires_at <= created_at + interval '30 days'
            ),
            CONSTRAINT ai_tts_invalidation_coherent CHECK (
                (status = 'invalidated') = (invalidated_at IS NOT NULL)
                AND (status = 'invalidated') = (invalidation_reason IS NOT NULL)
            ),
            CONSTRAINT ai_tts_active_has_bytes CHECK (
                status <> 'active' OR byte_size IS NOT NULL
            ),
            CONSTRAINT ai_tts_deleted_only_when_invalidated CHECK (
                deletion_state <> 'deleted'
                OR (status = 'invalidated' AND deleted_at IS NOT NULL)
            ),
            CONSTRAINT ai_tts_lease_coherent CHECK (
                (lease_token IS NULL) = (lease_expires_at IS NULL)
            )
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX ai_tts_one_live_digest ON public.ai_tts_audio (cache_digest) "
        "WHERE status IN ('pending', 'active')"
    )
    op.execute("CREATE INDEX ai_tts_expiry_due ON public.ai_tts_audio (status, expires_at)")
    op.execute(
        "CREATE INDEX ai_tts_deletion_due ON public.ai_tts_audio (next_attempt_at) "
        "WHERE deletion_state = 'pending'"
    )
    op.execute("CREATE INDEX ai_tts_account ON public.ai_tts_audio (account_id)")

    identity = " OR ".join(f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in _IDENTITY_COLUMNS)
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION public.guard_ai_tts_audio()
        RETURNS trigger LANGUAGE plpgsql AS $guard$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'ai_tts_audio rows are retained as minimal metadata'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF ({identity}) THEN
                RAISE EXCEPTION 'ai_tts_audio identity and expiry are immutable'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END
        $guard$
        """
    )
    op.execute(
        "CREATE TRIGGER guard_ai_tts_audio BEFORE UPDATE OR DELETE ON public.ai_tts_audio "
        "FOR EACH ROW EXECUTE FUNCTION public.guard_ai_tts_audio()"
    )
    op.execute(
        "COMMENT ON TABLE public.ai_tts_audio IS "
        "'Private TTS audio index; bytes live in private object storage (D-19-M).'"
    )
    op.execute("GRANT SELECT, INSERT ON TABLE public.ai_tts_audio TO mokama_app")
    op.execute(
        "GRANT UPDATE (status, byte_size, invalidated_at, invalidation_reason, "
        "deletion_state, deleted_at, deletion_attempts, next_attempt_at, lease_token, "
        "lease_expires_at, last_error, updated_at) ON TABLE public.ai_tts_audio TO mokama_app"
    )


def downgrade() -> None:
    op.execute(
        """
        DO $guard$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.ai_tts_audio) THEN
                RAISE EXCEPTION 'refusing to discard AI TTS audio records'
                    USING DETAIL = 'ai_tts_audio holds rows';
            END IF;
        END
        $guard$
        """
    )
    op.execute("DROP TABLE IF EXISTS public.ai_tts_audio")
    op.execute("DROP FUNCTION IF EXISTS public.guard_ai_tts_audio()")
