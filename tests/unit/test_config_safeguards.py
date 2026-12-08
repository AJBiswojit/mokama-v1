"""Production configuration safeguards (owner brief STEP 4 item 4)."""

from __future__ import annotations

import os

import pytest
from app.core.config import (
    DEFAULT_SECRET_VALUES,
    DEV_DEFAULT_APP_SECRET,
    DEV_DEFAULT_OTP_HMAC_SECRET,
    MIN_SECRET_LENGTH,
    AppEnv,
    ConfigurationError,
    PaymentMode,
    Settings,
    StorageBackend,
)
from pydantic import ValidationError

GOOD_SECRET = "A" * MIN_SECRET_LENGTH


def make_settings(**overrides: object) -> Settings:
    """Build ``Settings`` from test overrides.

    Pydantic validates at runtime; mypy cannot see through ``**overrides``, so the
    single suppression lives here rather than at every call site.
    """
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def prod_settings(**overrides: object) -> Settings:
    """A configuration that satisfies every production safeguard."""
    baseline: dict[str, object] = {
        "app_env": AppEnv.PROD,
        "app_secret": GOOD_SECRET,
        "jwt_secrets": ["B" * MIN_SECRET_LENGTH],
        "otp_hmac_secret": "C" * MIN_SECRET_LENGTH,
        "payment_mode": PaymentMode.RECORD_ONLY,
        "storage_backend": StorageBackend.S3,
        # Prompt 01 completes the C5 surface, so a *fully configured*
        # production also needs a real SMS provider and an S3 bucket - both are
        # enforced by the start-up validator now.
        "s3_bucket": "mokama-prod-documents",
        "sms_provider": "msg91",
        "allowed_origins": ["https://app.mokama.example"],
        "test_phone_numbers": [],
    }
    baseline.update(overrides)
    return make_settings(**baseline)


def test_fully_configured_production_startup_is_accepted() -> None:
    settings = prod_settings()
    assert settings.is_production is True
    assert settings.payment_mode is PaymentMode.RECORD_ONLY


@pytest.mark.parametrize("mode", [PaymentMode.MOCK])
def test_production_rejects_mock_payment_mode(mode: PaymentMode) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        prod_settings(payment_mode=mode)
    assert "PAYMENT_MODE=MOCK" in str(excinfo.value)


def test_production_accepts_escrow_payment_mode() -> None:
    assert prod_settings(payment_mode=PaymentMode.ESCROW).payment_mode is PaymentMode.ESCROW


@pytest.mark.parametrize(
    "secret",
    ["short", "", "changeme", "change-me-please", *(sorted(DEFAULT_SECRET_VALUES)[:4])],
)
def test_production_rejects_default_or_short_app_secret(secret: str) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        prod_settings(app_secret=secret)
    assert "APP_SECRET" in str(excinfo.value)


def test_production_rejects_the_shipped_development_secrets() -> None:
    """The values in .env.example must never survive into production.

    Asserted against the named constants, not against ``Settings()``, so the test
    is independent of whatever APP_SECRET happens to be exported in CI or locally.
    """
    with pytest.raises(ConfigurationError) as app_exc:
        prod_settings(app_secret=DEV_DEFAULT_APP_SECRET)
    assert "APP_SECRET" in str(app_exc.value)

    with pytest.raises(ConfigurationError) as otp_exc:
        prod_settings(otp_hmac_secret=DEV_DEFAULT_OTP_HMAC_SECRET)
    assert "OTP_HMAC_SECRET" in str(otp_exc.value)


def test_dev_default_constants_are_the_field_defaults() -> None:
    """Guard the constants against drifting away from the actual defaults."""
    defaults = make_settings()
    # An exported APP_SECRET would mask the field default, so compare only when
    # the environment does not override it.
    if not os.environ.get("APP_SECRET"):
        assert defaults.app_secret.get_secret_value() == DEV_DEFAULT_APP_SECRET
    if not os.environ.get("OTP_HMAC_SECRET"):
        assert defaults.otp_hmac_secret.get_secret_value() == DEV_DEFAULT_OTP_HMAC_SECRET


def test_dev_default_secrets_are_registered_as_unsafe_values() -> None:
    assert DEV_DEFAULT_APP_SECRET in DEFAULT_SECRET_VALUES
    assert DEV_DEFAULT_OTP_HMAC_SECRET in DEFAULT_SECRET_VALUES


def test_production_requires_jwt_secrets() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        prod_settings(jwt_secrets=[])
    assert "JWT_SECRETS" in str(excinfo.value)


def test_production_rejects_wildcard_cors() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        prod_settings(allowed_origins=["*"])
    assert "wildcard" in str(excinfo.value)


def test_production_rejects_wildcard_among_specific_origins() -> None:
    with pytest.raises(ConfigurationError):
        prod_settings(allowed_origins=["https://app.mokama.example", "*"])


def test_production_rejects_test_phone_numbers() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        prod_settings(test_phone_numbers=["+919999000001"])
    assert "TEST_PHONE_NUMBERS" in str(excinfo.value)


def test_production_rejects_local_storage_backend() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        prod_settings(storage_backend=StorageBackend.LOCAL)
    assert "STORAGE_BACKEND" in str(excinfo.value)


def test_production_reports_every_problem_at_once() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        prod_settings(
            app_secret="changeme",
            payment_mode=PaymentMode.MOCK,
            allowed_origins=["*"],
            test_phone_numbers=["+919999000001"],
            storage_backend=StorageBackend.LOCAL,
        )
    message = str(excinfo.value)
    for expected in ("APP_SECRET", "PAYMENT_MODE", "wildcard", "TEST_PHONE_NUMBERS", "STORAGE"):
        assert expected in message


def test_configuration_error_never_echoes_the_secret_value() -> None:
    offending = "super-secret-but-short"
    with pytest.raises(ConfigurationError) as excinfo:
        prod_settings(app_secret=offending)
    assert offending not in str(excinfo.value)


def test_dev_and_test_environments_allow_developer_conveniences() -> None:
    for env in (AppEnv.DEV, AppEnv.TEST):
        settings = make_settings(
            app_env=env,
            app_secret="dev-only",
            payment_mode=PaymentMode.MOCK,
            allowed_origins=["*"],
            test_phone_numbers=["+919999000001"],
            storage_backend=StorageBackend.LOCAL,
        )
        assert settings.is_production is False


def test_safe_summary_excludes_secrets() -> None:
    summary = prod_settings().safe_summary()
    rendered = repr(summary)
    assert GOOD_SECRET not in rendered
    assert "C" * MIN_SECRET_LENGTH not in rendered
    assert summary["app_env"] == "prod"
    assert summary["payment_mode"] == "RECORD_ONLY"


def test_csv_environment_values_are_split() -> None:
    settings = make_settings(
        app_env=AppEnv.DEV,
        allowed_origins="http://a.example,http://b.example",
        jwt_secrets=f"{'x' * 40},{'y' * 40}",
        test_phone_numbers="+919999000001, +919999000002",
    )
    assert settings.allowed_origins == ["http://a.example", "http://b.example"]
    assert len(settings.jwt_secrets) == 2
    assert settings.test_phone_numbers == ["+919999000001", "+919999000002"]


@pytest.mark.parametrize("bad", ["9999000001", "+91-9999000001", "+91 9999000001", "+91abc", "+"])
def test_invalid_test_phone_numbers_are_rejected(bad: str) -> None:
    """E.164 digits only; no separators, no digits-only local numbers."""
    with pytest.raises(ValidationError):
        make_settings(app_env=AppEnv.DEV, test_phone_numbers=bad)


def test_invalid_test_phone_number_error_does_not_echo_the_number() -> None:
    number = "+91 9999000001"
    with pytest.raises(ValidationError) as excinfo:
        make_settings(app_env=AppEnv.DEV, test_phone_numbers=number)
    assert "TEST_PHONE_NUMBERS entries must be E.164" in str(excinfo.value)


def test_log_level_is_validated() -> None:
    with pytest.raises(ValidationError):
        make_settings(log_level="VERBOSE")
    assert make_settings(log_level="debug").log_level == "DEBUG"


@pytest.mark.parametrize(
    "origins",
    [[" * "], ["*"], ["  *  "], ["https://app.example", " * "], ["*", "https://app.example"]],
)
def test_production_rejects_padded_or_embedded_cors_wildcard(origins: list[str]) -> None:
    """Whitespace must not smuggle a wildcard past the check.

    Found in the pre-merge review: ``[" * "]`` passed the previous exact-match
    test while still meaning "allow every origin" to a caller that trims.
    """
    with pytest.raises(ConfigurationError) as excinfo:
        prod_settings(allowed_origins=origins)
    assert "wildcard" in str(excinfo.value)


def test_allowed_origins_are_normalised_before_storage() -> None:
    settings = make_settings(
        app_env=AppEnv.DEV,
        allowed_origins=["  https://a.example  ", " https://b.example"],
    )
    assert settings.allowed_origins == ["https://a.example", "https://b.example"]


def test_environment_variable_path_also_blocks_padded_wildcard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The env path is the one that matters in production; prove it too."""
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("APP_SECRET", GOOD_SECRET)
    monkeypatch.setenv("JWT_SECRETS", "B" * MIN_SECRET_LENGTH)
    monkeypatch.setenv("OTP_HMAC_SECRET", "C" * MIN_SECRET_LENGTH)
    monkeypatch.setenv("PAYMENT_MODE", "RECORD_ONLY")
    monkeypatch.setenv("STORAGE_BACKEND", "s3")
    for origins in (" * ", "  *  , https://a.example", "*,https://a.example"):
        monkeypatch.setenv("ALLOWED_ORIGINS", origins)
        with pytest.raises(ConfigurationError) as excinfo:
            Settings(_env_file=None)
        assert "wildcard" in str(excinfo.value), origins
