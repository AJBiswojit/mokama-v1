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

    # --- Storage -----------------------------------------------------------
    storage_backend: StorageBackend = StorageBackend.LOCAL
    local_upload_dir: str = "local_uploads"
    max_upload_mb: int = Field(default=10, ge=1, le=100)

    # --- External providers (declared, not called in Prompt 00) ------------
    stt_api_key: SecretStr | None = None
    tts_api_key: SecretStr | None = None
    llm_api_key: SecretStr | None = None

    # --- Observability -----------------------------------------------------
    metrics_enabled: bool = False

    # --- Derived helpers ---------------------------------------------------
    @field_validator("allowed_origins", "jwt_secrets", "test_phone_numbers", mode="before")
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

    @property
    def is_production(self) -> bool:
        return self.app_env is AppEnv.PROD

    @property
    def is_test(self) -> bool:
        return self.app_env is AppEnv.TEST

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
            "payment_mode": self.payment_mode.value,
            "payment_provider": self.payment_provider,
            "storage_backend": self.storage_backend.value,
            "metrics_enabled": self.metrics_enabled,
            "db_pool_size": self.db_pool_size,
            "allowed_origins_count": len(self.allowed_origins),
            "test_phone_numbers_count": len(self.test_phone_numbers),
            "jwt_secrets_count": len(self.jwt_secrets),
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
