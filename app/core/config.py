"""Application configuration.

Prompt 00 implements the *production safeguards* only; the full variable
surface (every key in Part C5) is completed in Prompt 01. The rules encoded
here are the ones an early mistake would make unrecoverable:

* production must never run MOCK payments,
* production must never accept a placeholder secret,
* production must never enable the developer test-phone bypass,
* production must never allow wildcard CORS.

Every check raises :class:`ConfigurationError` so that ``create_app`` and the
worker entry points fail closed at import/startup time instead of silently
degrading. Error messages never echo the offending secret value.
"""

from __future__ import annotations

import enum
from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error
from functools import lru_cache
from typing import Annotated, Any

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class ConfigurationError(RuntimeError):
    """Raised when the process is configured in an unsafe way.

    Deliberately *not* an ``AppError``: it must escape the HTTP error envelope
    and abort start-up.
    """


class AppEnv(enum.StrEnum):
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


class PaymentMode(enum.StrEnum):
    """Payment modes from Part A2 / Part M1.

    MOCK is development, test and staging only; Part M forbids it for real
    users in production.
    """

    MOCK = "MOCK"
    ESCROW = "ESCROW"
    RECORD_ONLY = "RECORD_ONLY"


class StorageBackend(enum.StrEnum):
    """Where uploaded documents go.

    Part M7: the local filesystem adapter is development/test only; production
    requires scanned private object storage.
    """

    LOCAL = "local"
    S3 = "s3"


class FundingMode(enum.StrEnum):
    """Default escrow funding model (Part A D9 / Part F2).

    ``FULL_UPFRONT`` funds the whole job at booking; ``PER_DAY_TRANCHE`` funds
    rolling daily tranches. The per-job column overrides this default in
    Prompt 13; Prompt 01 only records and validates the configured value.
    """

    FULL_UPFRONT = "full_upfront"
    PER_DAY_TRANCHE = "per_day_tranche"


class GatewayFeePayer(enum.StrEnum):
    """Who absorbs payment-gateway fees (Part F, Part C5)."""

    PLATFORM = "platform"
    WORKER = "worker"
    EMPLOYER = "employer"
    SPLIT = "split"


#: Anything shorter than this cannot be a real secret for HS256 tokens.
MIN_SECRET_LENGTH = 32

#: The development defaults shipped in .env.example and used as field defaults.
#: They are named constants so tests can assert on them without reading the
#: ambient environment, and so the production validator can reject them by value.
DEV_DEFAULT_APP_SECRET = "mokama-dev-only-secret-0000000000000000"  # noqa: S105 - public placeholder
DEV_DEFAULT_OTP_HMAC_SECRET = "mokama-dev-only-otp-hmac-000000000000000"  # noqa: S105

#: Secrets that the pack itself ships as examples. Seeing any of them in
#: production means the operator copied .env.example and forgot to rotate.
DEFAULT_SECRET_VALUES: frozenset[str] = frozenset(
    {
        "changeme",
        "change-me",
        "secret",
        "dev-secret",
        "dev-only-secret",
        "insecure",
        "test",
        "password",
        "mokama",
        "mokama-dev-secret",
        "your-secret-here",
        "replace-me",
        # The shipped development defaults are explicitly unsafe.
        DEV_DEFAULT_APP_SECRET,
        DEV_DEFAULT_OTP_HMAC_SECRET,
    }
)


def _looks_like_default_secret(value: str) -> bool:
    normalised = value.strip().lower()
    if len(normalised) < MIN_SECRET_LENGTH:
        return True
    if normalised in DEFAULT_SECRET_VALUES:
        return True
    return any(
        marker in normalised
        for marker in ("changeme", "change-me", "replace-me", "dev-only", "example-secret")
    )


#: Provider values that cannot confirm real production SMS delivery.
CONSOLE_PROVIDERS: frozenset[str] = frozenset({"console", "fake", "mock", "disabled", "none", ""})
DISABLED_PROVIDERS: frozenset[str] = frozenset({"disabled", "fake", "mock", "none", ""})

#: Private aliases used inside the validator (kept short for line length).
_CONSOLE_PROVIDERS = CONSOLE_PROVIDERS
_DISABLED_PROVIDERS = DISABLED_PROVIDERS


class Settings(BaseSettings):
    """Process configuration loaded from the environment (and ``.env``)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        validate_default=True,
    )

    # --- App (Part C5) -----------------------------------------------------
    app_env: AppEnv = AppEnv.DEV
    app_name: str = "MoKama API"
    app_secret: SecretStr = SecretStr(DEV_DEFAULT_APP_SECRET)
    allowed_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)
    log_level: str = "INFO"
    request_id_header: str = "X-Request-ID"

    # --- Database ----------------------------------------------------------
    database_url: str = "postgresql+asyncpg://postgres@127.0.0.1:5432/mokama_dev"
    # Operator-only Alembic connection; never passed into application containers.
    migration_database_url: str | None = Field(default=None, min_length=1, repr=False)
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_pool_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    db_connect_timeout_seconds: float = Field(default=3.0, gt=0, le=60)
    db_readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    # --- Redis -------------------------------------------------------------
    redis_url: str = "redis://127.0.0.1:6379/0"
    redis_socket_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    redis_connect_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    # --- Auth (subset needed by the safeguards) ----------------------------
    jwt_secrets: Annotated[list[str], NoDecode] = Field(default_factory=list)
    admin_jwt_secrets: Annotated[list[str], NoDecode] = Field(default_factory=list, repr=False)
    identity_encryption_keys: Annotated[list[str], NoDecode] = Field(
        default_factory=list, repr=False
    )
    otp_hmac_secret: SecretStr = SecretStr(DEV_DEFAULT_OTP_HMAC_SECRET)
    access_ttl_seconds: int = Field(default=900, gt=0)
    refresh_ttl_days: int = Field(default=30, gt=0)
    #: Development/test only. Part C5: the app must refuse to start in prod
    #: when this is set. Values are E.164 digits, for example +919999000001.
    test_phone_numbers: Annotated[list[str], NoDecode] = Field(default_factory=list)
    enforce_no_test_numbers_in_prod: bool = True

    # --- Payments ----------------------------------------------------------
    payment_mode: PaymentMode = PaymentMode.MOCK
    payment_provider: str = "mock"
    mock_payment_state_path: str | None = None

    # --- Storage -----------------------------------------------------------
    storage_backend: StorageBackend = StorageBackend.LOCAL
    local_upload_dir: str = "local_uploads"
    max_upload_mb: int = Field(default=10, ge=1, le=100)

    # --- OTP delivery (Part C5) --------------------------------------------
    #: Production must select an explicitly configured real adapter. The
    #: development default is not a provider implementation and never logs codes.
    sms_provider: str = "console"
    sms_api_key: SecretStr | None = None
    whatsapp_provider: str = "disabled"
    otp_sender_id: str | None = None
    otp_template_id: str | None = None

    # --- Bot check (Part C5) -----------------------------------------------
    captcha_provider: str = "disabled"
    captcha_secret: SecretStr | None = None

    # --- Object storage (Part C5) ------------------------------------------
    s3_endpoint: str | None = None
    s3_bucket: str | None = None
    s3_access_key: SecretStr | None = None
    s3_secret_key: SecretStr | None = None

    # --- Payments (Part C5) -------------------------------------------------
    payment_key_id: str | None = None
    payment_key_secret: SecretStr | None = None
    payment_webhook_secret: SecretStr | None = None
    funding_mode: FundingMode = FundingMode.FULL_UPFRONT
    gateway_fee_payer: GatewayFeePayer = GatewayFeePayer.PLATFORM

    # --- AI providers (Part C5) --------------------------------------------
    ai_enabled: bool = False
    # Comma-separated AIFeature values switched off without a deploy (kill switches).
    # Not HTTP-editable. Unknown names fail validation at startup.
    ai_disabled_features: str = ""
    stt_provider: str = "fake"
    tts_provider: str = "fake"
    llm_provider: str = "fake"
    stt_api_key: SecretStr | None = None
    tts_api_key: SecretStr | None = None
    llm_api_key: SecretStr | None = None

    # --- Observability -----------------------------------------------------
    metrics_enabled: bool = False
    #: Error-reporting DSN. Optional; never logged (see ``redaction``).
    sentry_dsn: str | None = None

    # --- Idempotency (Prompt 01 infrastructure) ----------------------------
    #: Part C4: HTTP idempotency keys are kept for 24 hours by default.
    idempotency_ttl_seconds: int = Field(default=24 * 60 * 60, gt=0)
    #: How long a reservation may be owned before another request may reclaim
    #: it. This is the crash-recovery lease, not the replay window.
    idempotency_lease_seconds: int = Field(default=30, gt=0)
    #: Bounded wait for an in-flight twin request before answering 409.
    idempotency_wait_seconds: float = Field(default=2.0, ge=0, le=30)
    idempotency_poll_interval_seconds: float = Field(default=0.05, gt=0, le=1)
    #: Responses larger than this are not persisted for replay.
    idempotency_max_response_bytes: int = Field(default=256 * 1024, gt=0)

    # --- Rate limiting (Prompt 01 infrastructure) --------------------------
    #: Number of reverse-proxy hops in front of this process whose
    #: ``X-Forwarded-For`` entries are trustworthy. ``0`` means "no proxy": the
    #: header is ignored entirely and the socket peer address is used. This is
    #: security-critical: with ``0`` (the default, and the only safe value for a
    #: directly exposed process) a client cannot rotate its own identity by
    #: sending the header, which previously let one caller bypass OTP and login
    #: rate limits completely.
    trusted_proxy_hops: int = Field(default=0, ge=0, le=10)
    rate_limit_enabled: bool = True
    #: Default policy: 60 requests per 60 seconds (owner-approved default).
    rate_limit_default_limit: int = Field(default=60, ge=1)
    rate_limit_default_window_seconds: int = Field(default=60, gt=0)
    #: Security-critical limiters must fail closed when Redis is unavailable.
    ratelimit_fail_closed: bool = True
    notification_outbox_max_attempts: int = Field(default=5, ge=1, le=5)
    notification_delivery_max_attempts: int = Field(default=5, ge=1, le=5)
    notification_retry_initial_seconds: int = Field(default=30, ge=1, le=900)
    notification_retry_multiplier: float = Field(default=2.0, ge=1.0, le=2.0)
    notification_retry_jitter_fraction: float = Field(default=0.2, ge=0.0, le=0.2)
    notification_retry_max_seconds: int = Field(default=900, ge=30, le=900)
    notification_claim_lease_seconds: int = Field(default=120, ge=30, le=900)

    # --- Scheduler (Prompt 09 deadline engine) ----------------------------
    #: Binding Part E11 cadence: tick every 15 seconds, claim at most 50 due
    #: rows, hold each claim for 2 minutes, and give up after 6 attempts.
    #: The maxima are contract bounds: they may be lowered for tests but never
    #: raised above the approved values.
    scheduler_poll_seconds: int = Field(default=15, ge=1, le=15)
    scheduler_batch_size: int = Field(default=50, ge=1, le=50)
    scheduler_lease_seconds: int = Field(default=120, ge=5, le=120)
    scheduler_max_attempts: int = Field(default=6, ge=1, le=6)
    #: ``/readyz`` fails when the scheduler heartbeat is older than 60 seconds
    #: (binding Part E11 step 7).
    scheduler_heartbeat_max_age_seconds: int = Field(default=60, ge=10, le=600)
    #: Heartbeat keys expire so a dead worker cannot look alive forever.
    scheduler_heartbeat_ttl_seconds: int = Field(default=120, ge=30, le=600)

    # --- Pagination (Prompt 01 infrastructure) ----------------------------
    pagination_cursor_ttl_seconds: int = Field(default=24 * 60 * 60, gt=0)
    pagination_default_limit: int = Field(default=20, ge=1, le=100)
    pagination_max_limit: int = Field(default=100, ge=1, le=500)

    # --- Derived helpers ---------------------------------------------------
    @field_validator(
        "allowed_origins",
        "jwt_secrets",
        "admin_jwt_secrets",
        "identity_encryption_keys",
        "test_phone_numbers",
        mode="before",
    )
    @classmethod
    def _split_csv(cls, value: Any) -> Any:
        """Accept ``a,b,c`` from the environment as a list.

        ``NoDecode`` disables pydantic-settings' JSON decoding so that a plain
        comma-separated variable works, which is what Part C5 describes for
        ``JWT_SECRETS`` and ``ALLOWED_ORIGINS``.
        """
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        if isinstance(value, list):
            # Normalise programmatic input too (tests, factories, future callers).
            return [str(item).strip() for item in value if str(item).strip()]
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
        upper = value.upper()
        if upper not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(allowed)}")
        return upper

    @field_validator("jwt_secrets")
    @classmethod
    def _validate_jwt_short_secrets(cls, value: list[str]) -> list[str]:
        if any(len(secret) < MIN_SECRET_LENGTH for secret in value):
            raise ValueError(
                f"every JWT_SECRETS entry must be at least {MIN_SECRET_LENGTH} characters"
            )
        return value

    @model_validator(mode="after")
    def _admin_secret_domains(self) -> Settings:
        other = {
            *self.jwt_secrets,
            self.app_secret.get_secret_value(),
            self.otp_hmac_secret.get_secret_value(),
        }
        if len(set(self.admin_jwt_secrets)) != len(self.admin_jwt_secrets) or any(
            self._secret_is_default(key) or key in other for key in self.admin_jwt_secrets
        ):
            raise ConfigurationError("Invalid or shared administrator signing keys")
        try:
            keys = [urlsafe_b64decode(key) for key in self.identity_encryption_keys]
            if len(keys) != len(set(keys)) or any(
                len(raw) != 32
                or urlsafe_b64encode(raw).decode() != value
                or value in other
                or value in self.admin_jwt_secrets
                for raw, value in zip(keys, self.identity_encryption_keys, strict=True)
            ):
                raise ValueError
        except (ValueError, Error) as exc:
            raise ConfigurationError("Invalid identity encryption keyring") from exc
        if self.admin_jwt_secrets and not keys:
            raise ConfigurationError("Admin signing keys require identity encryption keys")
        return self

    @field_validator("test_phone_numbers")
    @classmethod
    def _validate_test_phone_numbers(cls, value: list[str]) -> list[str]:
        for number in value:
            if not number.startswith("+") or not number[1:].isdigit() or not 8 <= len(number) <= 16:
                raise ValueError(
                    "TEST_PHONE_NUMBERS entries must be E.164, e.g. +919999000001 "
                    "(value withheld from this message)"
                )
        return value

    @field_validator(
        "sms_provider",
        "whatsapp_provider",
        "captcha_provider",
        "stt_provider",
        "tts_provider",
        "llm_provider",
        "payment_provider",
    )
    @classmethod
    def _normalise_provider(cls, value: str) -> str:
        """Lower-case and trim provider names so guards cannot be bypassed by case.

        Without this, ``SMS_PROVIDER=CONSOLE`` would sail past a production
        check written against ``"console"``.
        """
        return value.strip().lower()

    @field_validator("sentry_dsn")
    @classmethod
    def _validate_sentry_dsn(cls, value: str | None) -> str | None:
        """Accept only an http(s) DSN; the value is a credential and is never logged."""
        if value is None or not value.strip():
            return None
        candidate = value.strip()
        if not candidate.startswith(("http://", "https://")):
            raise ValueError(
                "SENTRY_DSN must start with http:// or https:// (value withheld from this message)"
            )
        return candidate

    @property
    def is_production(self) -> bool:
        return self.app_env is AppEnv.PROD

    @property
    def is_test(self) -> bool:
        return self.app_env is AppEnv.TEST

    @model_validator(mode="after")
    def _validate_infrastructure_limits(self) -> Settings:
        """Cross-field invariants for the Prompt 01 infrastructure settings."""
        problems: list[str] = []

        if self.pagination_default_limit > self.pagination_max_limit:
            problems.append(
                "PAGINATION_DEFAULT_LIMIT must not exceed PAGINATION_MAX_LIMIT "
                f"({self.pagination_default_limit} > {self.pagination_max_limit})"
            )
        if self.idempotency_lease_seconds > self.idempotency_ttl_seconds:
            problems.append(
                "IDEMPOTENCY_LEASE_SECONDS must not exceed IDEMPOTENCY_TTL_SECONDS; "
                "a lease that outlives the replay window strands reservations"
            )
        if self.idempotency_poll_interval_seconds > self.idempotency_wait_seconds > 0:
            problems.append(
                "IDEMPOTENCY_POLL_INTERVAL_SECONDS must not exceed IDEMPOTENCY_WAIT_SECONDS"
            )
        if problems:
            raise ConfigurationError("invalid configuration:\n  - " + "\n  - ".join(problems))
        return self

    @model_validator(mode="after")
    def _production_safeguards(self) -> Settings:
        """Refuse unsafe production configuration. Prompt 00 scope, Part C5/M1."""
        if not self.is_production:
            return self

        problems: list[str] = []

        if self._secret_is_default(self.app_secret.get_secret_value()):
            problems.append(
                f"APP_SECRET is missing, shorter than {MIN_SECRET_LENGTH} characters, "
                "or a known default value"
            )

        if self.jwt_secrets and any(self._secret_is_default(s) for s in self.jwt_secrets):
            problems.append("JWT_SECRETS contains a missing, short or default secret")
        if not self.jwt_secrets:
            problems.append("JWT_SECRETS must be set in production")

        if self._secret_is_default(self.otp_hmac_secret.get_secret_value()):
            problems.append("OTP_HMAC_SECRET is missing, short or a known default value")

        if self.payment_mode is PaymentMode.MOCK:
            problems.append(
                "PAYMENT_MODE=MOCK is forbidden in production; "
                "use ESCROW (after provider approval) or RECORD_ONLY"
            )

        if self.test_phone_numbers:
            problems.append(
                "TEST_PHONE_NUMBERS must be empty in production "
                f"(enforce flag: {self.enforce_no_test_numbers_in_prod})"
            )

        # Normalise before comparing: the env path strips entries, but values
        # supplied to Settings directly (tests, seed scripts, future callers)
        # must not be able to slip a padded "*" past the check.
        if any(origin.strip() == "*" for origin in self.allowed_origins):
            problems.append("ALLOWED_ORIGINS must not contain the wildcard '*' in production")

        if self.storage_backend is StorageBackend.LOCAL:
            problems.append(
                "STORAGE_BACKEND=local is development/test only; "
                "production requires scanned private object storage"
            )

        # --- C5 variables that become reachable in Prompt 01 --------------
        # Test/dev adapters are never a production delivery guarantee. The
        # auth module also defaults to an unavailable sender rather than fallback.
        if self.sms_provider.strip().lower() in _CONSOLE_PROVIDERS:
            problems.append(
                "SMS_PROVIDER must name a real delivery adapter in production; "
                "console, mock and disabled providers are forbidden"
            )

        if self.storage_backend is StorageBackend.S3 and not self.s3_bucket:
            problems.append("S3_BUCKET must be set when STORAGE_BACKEND=s3")

        if self.ai_enabled and not any(
            provider.strip().lower() in _DISABLED_PROVIDERS
            for provider in (self.stt_provider, self.tts_provider, self.llm_provider)
        ):
            pass  # every AI provider is configured; nothing to reject
        elif self.ai_enabled:
            problems.append(
                "AI_ENABLED=true requires real STT_PROVIDER, TTS_PROVIDER and "
                "LLM_PROVIDER values in production (fake providers are dev/test only)"
            )

        if problems:
            raise ConfigurationError(
                "unsafe production configuration:\n  - " + "\n  - ".join(problems)
            )
        return self

    @staticmethod
    def _secret_is_default(value: str) -> bool:
        return _looks_like_default_secret(value)

    def safe_summary(self) -> dict[str, Any]:
        """Non-secret view of the configuration, safe for logs and /readyz."""
        return {
            "app_env": self.app_env.value,
            "app_name": self.app_name,
            "log_level": self.log_level,
            "trusted_proxy_hops": self.trusted_proxy_hops,
            "payment_mode": self.payment_mode.value,
            "payment_provider": self.payment_provider,
            "storage_backend": self.storage_backend.value,
            "metrics_enabled": self.metrics_enabled,
            "db_pool_size": self.db_pool_size,
            "allowed_origins_count": len(self.allowed_origins),
            "test_phone_numbers_count": len(self.test_phone_numbers),
            "jwt_secrets_count": len(self.jwt_secrets),
            "sms_provider": self.sms_provider,
            "whatsapp_provider": self.whatsapp_provider,
            "captcha_provider": self.captcha_provider,
            "ai_enabled": self.ai_enabled,
            "funding_mode": self.funding_mode.value,
            "gateway_fee_payer": self.gateway_fee_payer.value,
            "rate_limit_enabled": self.rate_limit_enabled,
            "ratelimit_fail_closed": self.ratelimit_fail_closed,
            "idempotency_ttl_seconds": self.idempotency_ttl_seconds,
            "pagination_max_limit": self.pagination_max_limit,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings accessor.

    Tests clear the cache with ``get_settings.cache_clear()``; production code
    depends on :func:`app.core.deps.get_settings_dep` so it can be overridden.
    """
    return Settings()


def reset_settings_cache() -> None:
    """Clear the cached settings (tests and the sandbox helpers only)."""
    get_settings.cache_clear()
