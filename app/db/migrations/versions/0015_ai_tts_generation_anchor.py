"""AI TTS retention anchored to successful generation (Prompt 19, Batch 19C-2 closure, D-19-M).

Owner decision D-19-M (clarification B): the 30-day retention period starts at successful audio
generation, not at request admission. This revision therefore:

- adds ``generated_at`` (durable, set when a pending row becomes active);
- makes ``expires_at`` nullable, so a pending row carries no retention instant;
- requires ``expires_at = generated_at + 30 days`` exactly on an active row, set once at
  activation, and refuses any later change to ``generated_at`` or ``expires_at``.

``0014_ai_tts_audio`` is not edited. Its admission-anchored window constraint is replaced here.
No table is added or removed, so the application table count is unchanged.

Runtime privilege: ``mokama_app`` gains column-scoped UPDATE on ``generated_at`` and ``expires_at``
only. The existing 0014 trigger stays attached; its function is replaced by this revision.

Upgrade refuses while any ``ai_tts_audio`` row exists, because a 0014 pending row carries an
admission-time expiry that the generation-anchored check cannot accept. Downgrade refuses while
any row exists that the 0014 window would reject, and otherwise restores the exact 0014 guard.
"""

from __future__ import annotations

from alembic import op

revision = "0015_ai_tts_generation_anchor"
down_revision = "0014_ai_tts_audio"
branch_labels = None
depends_on = None

# Identity columns from 0014, excluding expires_at (handled by the retention rule below).
_IDENTITY_COLUMNS = (
    "id",
    "account_id",
    "source_kind",
    "source_id",
    "cache_digest",
    "storage_key",
    "created_at",
    "locale",
    "provider_language",
    "speaker",
    "model",
    "sample_rate_hz",
    "template_version",
    "characters",
)


def _guard_function_0015() -> str:
    identity = " OR ".join(f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in _IDENTITY_COLUMNS)
    return f"""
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
            -- The retention instant is written once, by the pending -> active transition, and
            -- never otherwise. Invalidated and failed rows can never acquire one.
            IF (NEW.generated_at IS DISTINCT FROM OLD.generated_at
                OR NEW.expires_at IS DISTINCT FROM OLD.expires_at)
               AND NOT (OLD.status = 'pending' AND NEW.status = 'active'
                        AND OLD.generated_at IS NULL AND OLD.expires_at IS NULL) THEN
                RAISE EXCEPTION 'ai_tts_audio retention instant is immutable'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END
        $guard$
    """


def _guard_function_0014() -> str:
    identity = " OR ".join(
        f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in (*_IDENTITY_COLUMNS, "expires_at")
    )
    return f"""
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


def upgrade() -> None:
    op.execute(
        """
        DO $guard$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.ai_tts_audio) THEN
                RAISE EXCEPTION 'refusing to re-anchor AI TTS retention over existing rows'
                    USING DETAIL = 'ai_tts_audio holds rows';
            END IF;
        END
        $guard$
        """
    )
    op.execute("ALTER TABLE public.ai_tts_audio ADD COLUMN generated_at timestamptz")
    op.execute("ALTER TABLE public.ai_tts_audio ALTER COLUMN expires_at DROP NOT NULL")
    op.execute("ALTER TABLE public.ai_tts_audio DROP CONSTRAINT ai_tts_expiry_window")
    op.execute(
        """
        ALTER TABLE public.ai_tts_audio ADD CONSTRAINT ai_tts_retention_anchor CHECK (
            (generated_at IS NULL) = (expires_at IS NULL)
            AND (expires_at IS NULL OR expires_at = generated_at + interval '30 days')
            AND (status <> 'pending' OR generated_at IS NULL)
            AND (status <> 'active' OR generated_at IS NOT NULL)
        )
        """
    )
    op.execute(_guard_function_0015())
    op.execute(
        "COMMENT ON COLUMN public.ai_tts_audio.generated_at IS "
        "'Durable instant of successful generation; the 30-day retention starts here (D-19-M).'"
    )
    op.execute("GRANT UPDATE (generated_at, expires_at) ON TABLE public.ai_tts_audio TO mokama_app")


def downgrade() -> None:
    op.execute(
        """
        DO $guard$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.ai_tts_audio) THEN
                IF EXISTS (
                    SELECT 1 FROM public.ai_tts_audio
                    WHERE expires_at IS NULL
                       OR expires_at <= created_at
                       OR expires_at > created_at + interval '30 days'
                ) THEN
                    RAISE EXCEPTION 'refusing to downgrade AI TTS retention anchor'
                        USING DETAIL = 'pending rows or expiries outside the 0014 window exist';
                END IF;
            END IF;
        END
        $guard$
        """
    )
    # Restore the exact 0014 guard first, so no later statement depends on generated_at.
    op.execute(_guard_function_0014())
    op.execute(
        "REVOKE UPDATE (generated_at, expires_at) ON TABLE public.ai_tts_audio FROM mokama_app"
    )
    op.execute("ALTER TABLE public.ai_tts_audio DROP CONSTRAINT ai_tts_retention_anchor")
    op.execute("ALTER TABLE public.ai_tts_audio ALTER COLUMN expires_at SET NOT NULL")
    op.execute(
        "ALTER TABLE public.ai_tts_audio ADD CONSTRAINT ai_tts_expiry_window CHECK ("
        "expires_at > created_at AND expires_at <= created_at + interval '30 days')"
    )
    op.execute("ALTER TABLE public.ai_tts_audio DROP COLUMN generated_at")
