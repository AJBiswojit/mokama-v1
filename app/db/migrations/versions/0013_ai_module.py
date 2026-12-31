"""AI accounting foundation (Prompt 19, owner-approved design).

Adds four tables. Money is integer micro-INR (1 INR = 1,000,000 micro-INR); no floats.

- ``ai_price_versions``: immutable, verified price versions per provider, model, feature and
  billing unit. Versions for the same provider, model and feature may never overlap. The
  effective window ends at the earliest of ``expires_at`` (exclusive), 00:00 IST on the 90th day
  after ``verified_on`` (owner decision D-19-J), and any closure. A version may not start at or
  after its own stale instant.
- ``ai_price_closures``: append-only operator closures. A closure ends a version's window early
  at ``effective_until``, so a replacement or suspension can start at that instant. Closures only
  shorten windows. They are immutable, one per version, and SELECT-only for the runtime role.
- ``ai_budget_counters``: one row per IST month and scope (``global`` or a feature). Database
  CHECK constraints refuse any row where committed + reserved exceeds the limit. Unknown
  outcomes stay inside reserved and are tracked separately.
- ``ai_reservations``: conservative reservations taken before any provider submission. A
  reservation keeps the price version and IST period it was admitted under, so later price
  or month changes never alter historical accounting.
- ``ai_attempts``: durable attempt identity recorded before submission. A partial unique index
  allows at most one in-flight submission per reservation.

Runtime privileges: ``mokama_app`` has SELECT only on price versions. Price versions are
provisioned by the operator path (``scripts/provision_ai_price.py``), never by the runtime role.
UPDATE and DELETE are refused by trigger. Accounting tables take column-scoped UPDATE only
(see the grants below). Downgrade refuses while any reservation exists so accounting history is
never silently discarded.

Single linear head on top of ``0012_hourly_attendance_findings``. No merged migration is
modified and no financial migration is mixed into this file beyond AI accounting tables.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0013_ai_module"
down_revision: str | None = "0012_hourly_attendance_findings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FEATURES = "('stt', 'tts', 'job_parse', 'dispute_summary')"
_SCOPES = "('global', 'stt', 'tts', 'job_parse', 'dispute_summary')"

_IMMUTABLE_PRICE = """
CREATE OR REPLACE FUNCTION public.guard_ai_price_version_immutable()
RETURNS trigger LANGUAGE plpgsql AS $guard$
BEGIN
    RAISE EXCEPTION 'AI price versions are immutable' USING ERRCODE = '55000';
END
$guard$
"""

# Owner decision D-19-J: a verified price is stale at 00:00 IST on the 90th day after verified_on.
# The same expression is used for every window end below, so the database and the Python selector
# (``app.modules.ai.pricing.PriceVersion.effective_end``) agree on every instant.
_STALE_AT = "((verified_on + 90)::timestamp AT TIME ZONE 'Asia/Kolkata')"

_NO_OVERLAP = """
CREATE OR REPLACE FUNCTION public.guard_ai_price_version_overlap()
RETURNS trigger LANGUAGE plpgsql AS $guard$
DECLARE
    new_end timestamptz;
BEGIN
    PERFORM pg_advisory_xact_lock(
        hashtext(NEW.provider || '|' || NEW.model || '|' || NEW.feature)
    );
    new_end := LEAST(
        COALESCE(NEW.expires_at, 'infinity'::timestamptz),
        (NEW.verified_on + 90)::timestamp AT TIME ZONE 'Asia/Kolkata'
    );
    IF NEW.effective_from >= (NEW.verified_on + 90)::timestamp AT TIME ZONE 'Asia/Kolkata' THEN
        RAISE EXCEPTION 'AI price version starts after its verification window'
            USING ERRCODE = '23514',
                  CONSTRAINT = 'ai_price_versions_not_stale_at_start';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.ai_price_versions p
         WHERE p.provider = NEW.provider
           AND p.model = NEW.model
           AND p.feature = NEW.feature
           AND p.id <> NEW.id
           AND NEW.effective_from < LEAST(
                 COALESCE(p.expires_at, 'infinity'::timestamptz),
                 (p.verified_on + 90)::timestamp AT TIME ZONE 'Asia/Kolkata',
                 COALESCE((SELECT c.effective_until FROM public.ai_price_closures c
                            WHERE c.price_version_id = p.id), 'infinity'::timestamptz))
           AND p.effective_from < new_end
    ) THEN
        RAISE EXCEPTION 'overlapping AI price versions' USING ERRCODE = '23514',
            CONSTRAINT = 'ai_price_versions_no_overlap';
    END IF;
    RETURN NEW;
END
$guard$
"""

_CLOSURE_GUARD = """
CREATE OR REPLACE FUNCTION public.guard_ai_price_closure_insert()
RETURNS trigger LANGUAGE plpgsql AS $guard$
DECLARE
    v_provider text;
    v_model text;
    v_feature text;
    v_from timestamptz;
BEGIN
    SELECT p.provider, p.model, p.feature, p.effective_from
      INTO v_provider, v_model, v_feature, v_from
      FROM public.ai_price_versions p WHERE p.id = NEW.price_version_id;
    PERFORM pg_advisory_xact_lock(hashtext(v_provider || '|' || v_model || '|' || v_feature));
    IF NEW.effective_until <= v_from THEN
        RAISE EXCEPTION 'closure must end after the version starts' USING ERRCODE = '23514',
            CONSTRAINT = 'ai_price_closures_after_start';
    END IF;
    RETURN NEW;
END
$guard$
"""

_CLOSURE_IMMUTABLE = """
CREATE OR REPLACE FUNCTION public.guard_ai_price_closure_immutable()
RETURNS trigger LANGUAGE plpgsql AS $guard$
BEGIN
    RAISE EXCEPTION 'AI price closures are immutable' USING ERRCODE = '55000';
END
$guard$
"""


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE public.ai_price_versions (
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            provider text NOT NULL,
            model text NOT NULL,
            feature text NOT NULL,
            billing_unit text NOT NULL,
            currency text NOT NULL,
            effective_from timestamptz NOT NULL,
            expires_at timestamptz NULL,
            verified_on date NOT NULL,
            source_url text NOT NULL,
            input_rate_micro_inr bigint NULL,
            cached_input_rate_micro_inr bigint NULL,
            output_rate_micro_inr bigint NULL,
            rate_micro_inr bigint NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT pk_ai_price_versions PRIMARY KEY (id),
            CONSTRAINT ai_price_versions_identity CHECK (
                length(btrim(provider)) > 0 AND length(btrim(model)) > 0
            ),
            CONSTRAINT ai_price_versions_feature CHECK (feature IN {_FEATURES}),
            CONSTRAINT ai_price_versions_unit CHECK (billing_unit IN (
                'per_minute', 'per_1000_chars', 'per_million_tokens')),
            CONSTRAINT ai_price_versions_currency CHECK (currency = 'INR'),
            CONSTRAINT ai_price_versions_source CHECK (source_url LIKE 'https://%'),
            CONSTRAINT ai_price_versions_window CHECK (
                expires_at IS NULL OR expires_at > effective_from),
            CONSTRAINT ai_price_versions_rates_nonneg CHECK (
                COALESCE(input_rate_micro_inr, 0) >= 0
                AND COALESCE(cached_input_rate_micro_inr, 0) >= 0
                AND COALESCE(output_rate_micro_inr, 0) >= 0
                AND COALESCE(rate_micro_inr, 0) >= 0),
            CONSTRAINT ai_price_versions_rate_shape CHECK (
                (billing_unit = 'per_million_tokens'
                    AND input_rate_micro_inr IS NOT NULL
                    AND cached_input_rate_micro_inr IS NOT NULL
                    AND output_rate_micro_inr IS NOT NULL)
                OR (billing_unit <> 'per_million_tokens' AND rate_micro_inr IS NOT NULL)),
            CONSTRAINT uq_ai_price_versions_start UNIQUE (provider, model, feature, effective_from)
        )
        """
    )
    op.execute(_IMMUTABLE_PRICE)
    op.execute(_NO_OVERLAP)
    op.execute(
        "CREATE TRIGGER guard_ai_price_versions_immutable BEFORE UPDATE OR DELETE "
        "ON public.ai_price_versions FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_ai_price_version_immutable()"
    )
    op.execute(
        "CREATE TRIGGER guard_ai_price_versions_overlap BEFORE INSERT "
        "ON public.ai_price_versions FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_ai_price_version_overlap()"
    )
    op.execute(
        """
        CREATE TABLE public.ai_price_closures (
            price_version_id uuid NOT NULL,
            effective_until timestamptz NOT NULL,
            reason text NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT pk_ai_price_closures PRIMARY KEY (price_version_id),
            CONSTRAINT fk_ai_price_closures_version FOREIGN KEY (price_version_id)
                REFERENCES public.ai_price_versions (id) ON DELETE RESTRICT,
            CONSTRAINT ai_price_closures_reason CHECK (length(btrim(reason)) BETWEEN 1 AND 200)
        )
        """
    )
    op.execute(_CLOSURE_GUARD)
    op.execute(_CLOSURE_IMMUTABLE)
    op.execute(
        "CREATE TRIGGER guard_ai_price_closures_insert BEFORE INSERT "
        "ON public.ai_price_closures FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_ai_price_closure_insert()"
    )
    op.execute(
        "CREATE TRIGGER guard_ai_price_closures_immutable BEFORE UPDATE OR DELETE "
        "ON public.ai_price_closures FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_ai_price_closure_immutable()"
    )

    op.execute(
        f"""
        CREATE TABLE public.ai_budget_counters (
            period_key text NOT NULL,
            scope text NOT NULL,
            limit_micro_inr bigint NOT NULL,
            committed_micro_inr bigint NOT NULL DEFAULT 0,
            reserved_micro_inr bigint NOT NULL DEFAULT 0,
            unknown_micro_inr bigint NOT NULL DEFAULT 0,
            overrun_micro_inr bigint NOT NULL DEFAULT 0,
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT pk_ai_budget_counters PRIMARY KEY (period_key, scope),
            CONSTRAINT ai_budget_counters_period CHECK (period_key ~ '^[0-9]{{4}}-[0-9]{{2}}$'),
            CONSTRAINT ai_budget_counters_scope CHECK (scope IN {_SCOPES}),
            CONSTRAINT ai_budget_counters_limit CHECK (limit_micro_inr >= 0),
            CONSTRAINT ai_budget_counters_nonneg CHECK (
                committed_micro_inr >= 0 AND reserved_micro_inr >= 0 AND unknown_micro_inr >= 0
                AND overrun_micro_inr >= 0),
            CONSTRAINT ai_budget_counters_unknown_within_reserved CHECK (
                unknown_micro_inr <= reserved_micro_inr),
            CONSTRAINT ai_budget_counters_never_overspend CHECK (
                committed_micro_inr + reserved_micro_inr <= limit_micro_inr)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE public.ai_reservations (
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            reservation_key text NOT NULL,
            period_key text NOT NULL,
            feature text NOT NULL,
            price_version_id uuid NOT NULL,
            max_attempts integer NOT NULL,
            reserved_micro_inr bigint NOT NULL,
            intent_fingerprint text NOT NULL,
            actual_micro_inr bigint NULL,
            authoritative_micro_inr bigint NULL,
            state text NOT NULL,
            release_reason text NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            decided_at timestamptz NULL,
            CONSTRAINT pk_ai_reservations PRIMARY KEY (id),
            CONSTRAINT uq_ai_reservations_key UNIQUE (reservation_key),
            CONSTRAINT fk_ai_reservations_price FOREIGN KEY (price_version_id)
                REFERENCES public.ai_price_versions (id) ON DELETE RESTRICT,
            CONSTRAINT ai_reservations_feature CHECK (feature IN {_FEATURES}),
            CONSTRAINT ai_reservations_period CHECK (period_key ~ '^[0-9]{{4}}-[0-9]{{2}}$'),
            CONSTRAINT ai_reservations_attempts CHECK (max_attempts BETWEEN 1 AND 5),
            CONSTRAINT ai_reservations_amount CHECK (reserved_micro_inr > 0),
            CONSTRAINT ai_reservations_intent CHECK (intent_fingerprint ~ '^[0-9a-f]{{64}}$'),
            CONSTRAINT ai_reservations_actual CHECK (
                actual_micro_inr IS NULL OR actual_micro_inr >= 0),
            CONSTRAINT ai_reservations_authoritative CHECK (
                authoritative_micro_inr IS NULL OR authoritative_micro_inr >= 0),
            CONSTRAINT ai_reservations_state CHECK (state IN (
                'reserved', 'submitting', 'committed', 'released', 'unknown')),
            CONSTRAINT ai_reservations_committed_has_actual CHECK (
                (state = 'committed') = (actual_micro_inr IS NOT NULL)),
            CONSTRAINT ai_reservations_actual_within_reserve CHECK (
                actual_micro_inr IS NULL OR actual_micro_inr <= reserved_micro_inr),
            CONSTRAINT ai_reservations_release_reason CHECK (
                (state = 'released') = (release_reason IS NOT NULL))
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_ai_reservations_state_created ON public.ai_reservations "
        "(state, created_at)"
    )
    op.execute(
        """
        CREATE TABLE public.ai_attempts (
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            reservation_id uuid NOT NULL,
            attempt_no integer NOT NULL,
            state text NOT NULL,
            request_fingerprint text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz NULL,
            CONSTRAINT pk_ai_attempts PRIMARY KEY (id),
            CONSTRAINT fk_ai_attempts_reservation FOREIGN KEY (reservation_id)
                REFERENCES public.ai_reservations (id) ON DELETE RESTRICT,
            CONSTRAINT uq_ai_attempts_number UNIQUE (reservation_id, attempt_no),
            CONSTRAINT ai_attempts_number CHECK (attempt_no >= 1),
            CONSTRAINT ai_attempts_state CHECK (state IN (
                'submitting', 'succeeded', 'failed_before_send', 'unknown')),
            CONSTRAINT ai_attempts_fingerprint CHECK (length(request_fingerprint) = 64),
            CONSTRAINT ai_attempts_finished CHECK (
                (state = 'submitting') = (finished_at IS NULL))
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_ai_attempts_single_inflight ON public.ai_attempts "
        "(reservation_id) WHERE state = 'submitting'"
    )
    op.execute(
        "COMMENT ON TABLE public.ai_price_versions IS "
        "'Immutable verified AI price versions in integer micro-INR. Expiry is exclusive.'"
    )
    op.execute(
        "COMMENT ON TABLE public.ai_budget_counters IS "
        "'Database-authoritative monthly AI budget per IST period and scope.'"
    )
    op.execute(
        "COMMENT ON TABLE public.ai_reservations IS "
        "'Conservative AI spend reservations held until committed, released or unknown.'"
    )
    op.execute(
        "COMMENT ON TABLE public.ai_attempts IS "
        "'Durable provider attempt identity recorded before any submission.'"
    )
    # Least privilege (Prompt 19 §6): the runtime role reads prices but never creates them.
    op.execute("GRANT SELECT ON TABLE public.ai_price_versions TO mokama_app")
    op.execute("GRANT SELECT ON TABLE public.ai_price_closures TO mokama_app")
    op.execute(
        "COMMENT ON TABLE public.ai_price_closures IS "
        "'Append-only operator closures that end an AI price window early (D-19-J).'"
    )
    # Column-scoped UPDATE (Prompt 19 §6). Financial facts and identities are never writable by the
    # runtime role: reserved amounts, price bindings, limits, request fingerprints and linkage stay
    # read-only. The runtime writes only the lifecycle and settlement columns it owns.
    op.execute("GRANT SELECT, INSERT ON TABLE public.ai_budget_counters TO mokama_app")
    op.execute(
        "GRANT UPDATE (committed_micro_inr, reserved_micro_inr, unknown_micro_inr, "
        "overrun_micro_inr, updated_at) ON TABLE public.ai_budget_counters TO mokama_app"
    )
    op.execute("GRANT SELECT, INSERT ON TABLE public.ai_reservations TO mokama_app")
    op.execute(
        "GRANT UPDATE (state, updated_at, decided_at, release_reason, actual_micro_inr, "
        "authoritative_micro_inr) ON TABLE public.ai_reservations TO mokama_app"
    )
    op.execute("GRANT SELECT, INSERT ON TABLE public.ai_attempts TO mokama_app")
    op.execute("GRANT UPDATE (state, finished_at) ON TABLE public.ai_attempts TO mokama_app")
    _upgrade_ai_consent()
    _upgrade_evaluation_records()


AI_CONSENT_TYPES = ("ai_processing", "voice_processing", "ai_evaluation_retention")
_ORIGINAL_CONSENT_TYPES = ("terms", "privacy_notice", "data_processing", "marketing", "location")


def _upgrade_ai_consent() -> None:
    """Prompt 19 AI consent purposes on the existing ``consents`` table.

    Extends the CHECK on ``consent_type`` (defined in a merged migration, so it is replaced here,
    not edited there). AI consent history is append-only: a trigger refuses UPDATE and DELETE on
    AI purpose rows only, so the existing terms and privacy behaviour is unchanged.
    """
    all_types = ", ".join(f"'{value}'" for value in (*_ORIGINAL_CONSENT_TYPES, *AI_CONSENT_TYPES))
    op.execute("ALTER TABLE public.consents DROP CONSTRAINT ck_consents_consent_type_valid")
    op.execute(
        "ALTER TABLE public.consents ADD CONSTRAINT ck_consents_consent_type_valid "
        f"CHECK (consent_type IN ({all_types}))"
    )
    op.execute(
        """CREATE FUNCTION public.guard_ai_consent_history() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog AS $$
        BEGIN
            IF OLD.consent_type IN ('ai_processing', 'voice_processing', 'ai_evaluation_retention') THEN
                RAISE EXCEPTION 'AI consent history is append-only' USING ERRCODE = '55000';
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END $$"""
    )
    op.execute(
        "CREATE TRIGGER guard_ai_consent_history BEFORE UPDATE OR DELETE ON public.consents "
        "FOR EACH ROW EXECUTE FUNCTION public.guard_ai_consent_history()"
    )
    op.execute(
        "COMMENT ON FUNCTION public.guard_ai_consent_history() IS "
        "'AI consent rows are append-only history; withdrawal appends a new row.'"
    )


def _upgrade_evaluation_records() -> None:
    """Optional, redacted AI evaluation records (Prompt 19 Batch 19A).

    * Retention window is at most 180 days, enforced here (not only in the service).
    * ``redacted_text`` and ``deleted_at`` change together. The one permitted UPDATE is the
      deletion transition, which clears the text and sets ``deleted_at`` once. Every other
      column is immutable, and DELETE is refused, so deletion is a recorded state change.
    * The runtime role receives SELECT, INSERT and UPDATE only (no DELETE).
    """
    op.execute(
        """
        CREATE TABLE public.ai_evaluation_records (
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            account_id uuid NOT NULL,
            consent_version text NOT NULL,
            redacted_text text NULL,
            created_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL,
            deleted_at timestamptz NULL,
            CONSTRAINT pk_ai_evaluation_records PRIMARY KEY (id),
            CONSTRAINT fk_ai_evaluation_records_account FOREIGN KEY (account_id)
                REFERENCES public.users (id) ON DELETE RESTRICT,
            CONSTRAINT ck_ai_evaluation_retention_window CHECK (
                expires_at > created_at
                AND expires_at <= created_at + interval '180 days'),
            CONSTRAINT ck_ai_evaluation_text_or_deleted CHECK (
                (redacted_text IS NULL) = (deleted_at IS NOT NULL)),
            CONSTRAINT ck_ai_evaluation_text_length CHECK (
                redacted_text IS NULL OR char_length(redacted_text) <= 4000)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_ai_evaluation_records_expiry "
        "ON public.ai_evaluation_records (expires_at) WHERE deleted_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_ai_evaluation_records_account "
        "ON public.ai_evaluation_records (account_id, created_at)"
    )
    op.execute(
        """
        CREATE FUNCTION public.guard_ai_evaluation_records() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'AI evaluation records are not deleted by row; use deletion'
                    USING ERRCODE = '55000';
            END IF;
            IF OLD.deleted_at IS NOT NULL THEN
                RAISE EXCEPTION 'deleted AI evaluation record is immutable' USING ERRCODE = '55000';
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.account_id IS DISTINCT FROM OLD.account_id
               OR NEW.consent_version IS DISTINCT FROM OLD.consent_version
               OR NEW.created_at IS DISTINCT FROM OLD.created_at
               OR NEW.expires_at IS DISTINCT FROM OLD.expires_at
               OR NEW.redacted_text IS NOT NULL
               OR NEW.deleted_at IS NULL THEN
                RAISE EXCEPTION 'AI evaluation records change only by deletion'
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER guard_ai_evaluation_records BEFORE UPDATE OR DELETE "
        "ON public.ai_evaluation_records FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_ai_evaluation_records()"
    )
    op.execute(
        "COMMENT ON TABLE public.ai_evaluation_records IS "
        "'Redacted AI evaluation content, opt-in only, deleted at 180 days at most.'"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE public.ai_evaluation_records TO mokama_app")


def _downgrade_evaluation_records() -> None:
    op.execute(
        """
        DO $guard$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.ai_evaluation_records) THEN
                RAISE EXCEPTION 'refusing to discard AI evaluation records'
                    USING DETAIL = 'ai_evaluation_records holds rows';
            END IF;
        END
        $guard$
        """
    )
    op.execute("DROP TRIGGER IF EXISTS guard_ai_evaluation_records ON public.ai_evaluation_records")
    op.execute("DROP FUNCTION IF EXISTS public.guard_ai_evaluation_records()")
    op.execute("DROP TABLE IF EXISTS public.ai_evaluation_records")


def _downgrade_ai_consent() -> None:
    op.execute(
        """
        DO $guard$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.consents
                        WHERE consent_type IN ('ai_processing', 'voice_processing',
                                               'ai_evaluation_retention')) THEN
                RAISE EXCEPTION 'refusing to discard AI consent history'
                    USING DETAIL = 'consents holds AI purpose rows';
            END IF;
        END
        $guard$
        """
    )
    op.execute("DROP TRIGGER IF EXISTS guard_ai_consent_history ON public.consents")
    op.execute("DROP FUNCTION IF EXISTS public.guard_ai_consent_history()")
    op.execute("ALTER TABLE public.consents DROP CONSTRAINT ck_consents_consent_type_valid")
    original = ", ".join(f"'{value}'" for value in _ORIGINAL_CONSENT_TYPES)
    op.execute(
        "ALTER TABLE public.consents ADD CONSTRAINT ck_consents_consent_type_valid "
        f"CHECK (consent_type IN ({original}))"
    )


def downgrade() -> None:
    _downgrade_evaluation_records()
    _downgrade_ai_consent()
    op.execute(
        """
        DO $guard$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.ai_reservations)
               OR EXISTS (SELECT 1 FROM public.ai_budget_counters
                           WHERE committed_micro_inr > 0 OR reserved_micro_inr > 0
                              OR unknown_micro_inr > 0 OR overrun_micro_inr > 0) THEN
                RAISE EXCEPTION 'refusing to discard AI accounting history'
                    USING DETAIL = 'ai_reservations or ai_budget_counters holds money';
            END IF;
            IF EXISTS (SELECT 1 FROM public.ai_price_closures) THEN
                RAISE EXCEPTION 'refusing to discard AI price history'
                    USING DETAIL = 'ai_price_closures holds replacement or suspension records';
            END IF;
        END
        $guard$
        """
    )
    op.execute("DROP TABLE IF EXISTS public.ai_attempts")
    op.execute("DROP TABLE IF EXISTS public.ai_reservations")
    op.execute("DROP TABLE IF EXISTS public.ai_budget_counters")
    op.execute("DROP TABLE IF EXISTS public.ai_price_closures")
    op.execute("DROP TABLE IF EXISTS public.ai_price_versions")
    op.execute("DROP FUNCTION IF EXISTS public.guard_ai_price_closure_immutable()")
    op.execute("DROP FUNCTION IF EXISTS public.guard_ai_price_closure_insert()")
    op.execute("DROP FUNCTION IF EXISTS public.guard_ai_price_version_overlap()")
    op.execute("DROP FUNCTION IF EXISTS public.guard_ai_price_version_immutable()")
