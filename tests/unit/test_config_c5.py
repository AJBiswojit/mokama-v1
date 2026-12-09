"""Part C5 completeness and the Prompt 01 start-up validator.

Prompt 00 wired the *safeguards*; 21 of the 37 C5 variables existed only in
``.env.example``. This module proves that every C5 variable is now a real
setting, that unsafe production combinations still fail closed, and that the new
infrastructure limits are internally consistent.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from app.core.config import (
    DEFAULT_SECRET_VALUES,
    MIN_SECRET_LENGTH,
    AppEnv,
    ConfigurationError,
    FundingMode,
    GatewayFeePayer,
    PaymentMode,
    Settings,
    StorageBackend,
)
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]
PART_C = REPO_ROOT / "docs" / "guide" / "PART_C_architecture.md"


def make_settings(**overrides: object) -> Settings:
    """Build ``Settings`` from test overrides.

    Pydantic validates at runtime; mypy cannot see through ``**overrides``, so the
    single suppression lives here rather than at every call site.
    """
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def _c5_variables() -> set[str]:
    """Every variable named in the Part C5 table."""
    text = PART_C.read_text(encoding="utf-8")
    section = text.split("## C5.", 1)[1]
    return set(re.findall(r"`([A-Z][A-Z0-9_]{2,})`", section))


def prod_kwargs(**overrides: object) -> dict[str, object]:
    """A production configuration that satisfies every safeguard."""
    baseline: dict[str, object] = {
        "app_env": AppEnv.PROD,
        "app_secret": "P" * MIN_SECRET_LENGTH,
        "jwt_secrets": ["J" * MIN_SECRET_LENGTH],
        "otp_hmac_secret": "O" * MIN_SECRET_LENGTH,
        "payment_mode": PaymentMode.RECORD_ONLY,
        "storage_backend": StorageBackend.S3,
        "s3_bucket": "mokama-prod",
        "sms_provider": "msg91",
        "allowed_origins": ["https://app.mokama.in"],
    }
    baseline.update(overrides)
    return baseline


def test_every_part_c5_variable_is_a_setting() -> None:
    """The C5 table is the configuration contract; nothing may stay unwired."""
    fields = Settings.model_fields
    missing = sorted(name for name in _c5_variables() if name.lower() not in fields)
    assert not missing, f"C5 variables with no Settings field: {missing}"
    # The C5 table is a floor, not a ceiling: Prompt 01 adds infrastructure
    # settings (idempotency, rate limiting, pagination) that C5 predates.
    assert len(_c5_variables()) >= 37


def test_every_c5_variable_is_documented_in_env_example() -> None:
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    missing = sorted(name for name in _c5_variables() if name not in example)
    assert not missing, f"C5 variables missing from .env.example: {missing}"


@pytest.mark.parametrize(
    ("field", "variable"),
    [
        ("sms_provider", "SMS_PROVIDER"),
        ("sms_api_key", "SMS_API_KEY"),
        ("whatsapp_provider", "WHATSAPP_PROVIDER"),
        ("otp_sender_id", "OTP_SENDER_ID"),
        ("otp_template_id", "OTP_TEMPLATE_ID"),
        ("captcha_provider", "CAPTCHA_PROVIDER"),
        ("captcha_secret", "CAPTCHA_SECRET"),
        ("s3_endpoint", "S3_ENDPOINT"),
        ("s3_bucket", "S3_BUCKET"),
        ("s3_access_key", "S3_ACCESS_KEY"),
        ("s3_secret_key", "S3_SECRET_KEY"),
        ("payment_key_id", "PAYMENT_KEY_ID"),
        ("payment_key_secret", "PAYMENT_KEY_SECRET"),
        ("payment_webhook_secret", "PAYMENT_WEBHOOK_SECRET"),
        ("funding_mode", "FUNDING_MODE"),
        ("gateway_fee_payer", "GATEWAY_FEE_PAYER"),
        ("ai_enabled", "AI_ENABLED"),
        ("stt_provider", "STT_PROVIDER"),
        ("tts_provider", "TTS_PROVIDER"),
        ("llm_provider", "LLM_PROVIDER"),
        ("sentry_dsn", "SENTRY_DSN"),
    ],
)
def test_previously_unwired_c5_variables_load_from_the_environment(
    field: str, variable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each formerly-missing variable must actually be read from the env.

    Asserted through the environment (not the constructor) because that is the
    path production uses.
    """
    value = "false" if field == "ai_enabled" else "probe-value"
    if field == "sentry_dsn":
        value = "https://key@sentry.example/1"
    if field == "ai_enabled":
        value = "true"
    if field in {"funding_mode", "gateway_fee_payer"}:
        value = "per_day_tranche" if field == "funding_mode" else "split"
    monkeypatch.setenv(variable, value)
    settings = Settings(_env_file=None)
    loaded = getattr(settings, field)
    raw = loaded.get_secret_value() if hasattr(loaded, "get_secret_value") else loaded
    expected = value
    if field in {"funding_mode", "gateway_fee_payer"}:
        # An enum field: compare the stored value, not the repr.
        assert loaded.value == value
    elif field == "ai_enabled":
        assert raw is True
    else:
        assert raw == expected


def test_provider_names_are_normalised_to_lowercase() -> None:
    settings = make_settings(sms_provider="  CONSOLE ", captcha_provider="HCaptcha")
    assert settings.sms_provider == "console"
    assert settings.captcha_provider == "hcaptcha"


def test_production_rejects_console_sms_provider() -> None:
    """``console`` prints OTPs to the log: an impersonation tool in production."""
    with pytest.raises(ConfigurationError) as excinfo:
        make_settings(**prod_kwargs(sms_provider="console"))
    assert "SMS_PROVIDER" in str(excinfo.value)


@pytest.mark.parametrize(
    "provider", ["console", "CONSOLE", " Console ", "fake", "mock", "disabled", "none"]
)
def test_non_delivery_sms_providers_are_rejected_in_production(provider: str) -> None:
    with pytest.raises(ConfigurationError):
        make_settings(**prod_kwargs(sms_provider=provider))


def test_production_requires_an_s3_bucket_when_using_s3() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        make_settings(**prod_kwargs(s3_bucket=None))
    assert "S3_BUCKET" in str(excinfo.value)


def test_production_accepts_a_fully_configured_s3_and_sms_setup() -> None:
    settings = make_settings(**prod_kwargs())
    assert settings.storage_backend is StorageBackend.S3
    assert settings.s3_bucket == "mokama-prod"


def test_production_rejects_enabled_ai_with_fake_providers() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        make_settings(**prod_kwargs(ai_enabled=True))
    assert "AI_ENABLED" in str(excinfo.value)


def test_production_accepts_enabled_ai_with_real_providers() -> None:
    settings = make_settings(
        **prod_kwargs(
            ai_enabled=True, stt_provider="sarvam", tts_provider="sarvam", llm_provider="openai"
        ),
    )
    assert settings.ai_enabled is True


@pytest.mark.parametrize("dsn", ["not-a-url", "sentry://x", "ftp://x"])
def test_malformed_sentry_dsn_is_rejected(dsn: str) -> None:
    with pytest.raises(Exception, match="SENTRY_DSN"):
        make_settings(sentry_dsn=dsn)


def test_empty_sentry_dsn_becomes_none() -> None:
    assert make_settings(sentry_dsn="   ").sentry_dsn is None


def test_enum_parsing_is_strict() -> None:
    """An unknown funding mode must fail loudly, not silently default."""
    with pytest.raises(Exception):  # noqa: B017 - pydantic wraps it
        make_settings(funding_mode="nonsense")


def test_enum_defaults_match_the_specification() -> None:
    settings = Settings(_env_file=None)
    assert settings.funding_mode is FundingMode.FULL_UPFRONT
    assert settings.gateway_fee_payer is GatewayFeePayer.PLATFORM


def test_infrastructure_defaults_match_the_approved_values() -> None:
    """Owner-approved defaults: 24 h replay, 24 h cursor, 60 req/min."""
    settings = Settings(_env_file=None)
    assert settings.idempotency_ttl_seconds == 24 * 60 * 60
    assert settings.pagination_cursor_ttl_seconds == 24 * 60 * 60
    assert settings.rate_limit_default_limit == 60
    assert settings.rate_limit_default_window_seconds == 60
    assert settings.ratelimit_fail_closed is True
    assert settings.idempotency_lease_seconds < settings.idempotency_ttl_seconds


def test_lease_longer_than_the_replay_window_is_rejected() -> None:
    """A lease that outlives the window would strand reservations forever."""
    with pytest.raises(ConfigurationError, match="IDEMPOTENCY_LEASE_SECONDS"):
        make_settings(idempotency_ttl_seconds=60, idempotency_lease_seconds=120)


def test_pagination_default_above_maximum_is_rejected() -> None:
    """Caught by the field bound first; the cross-field check is a second net."""
    with pytest.raises(Exception, match="pagination_default_limit"):
        make_settings(pagination_default_limit=200, pagination_max_limit=100)
    with pytest.raises(ConfigurationError, match="PAGINATION_DEFAULT_LIMIT"):
        # Both inside their individual bounds, but inconsistent with each other.
        make_settings(pagination_default_limit=90, pagination_max_limit=50)


def test_poll_interval_above_wait_is_rejected() -> None:
    with pytest.raises(ConfigurationError, match="IDEMPOTENCY_POLL_INTERVAL_SECONDS"):
        make_settings(
            idempotency_wait_seconds=0.01,
            idempotency_poll_interval_seconds=0.5,
        )


def test_safe_summary_includes_the_new_surface_without_secrets() -> None:
    settings = make_settings(
        payment_key_secret="SUPER-SECRET-PAYMENT-KEY",
        s3_secret_key="SUPER-SECRET-S3",
        sentry_dsn="https://verysecret@sentry.example/1",
        captcha_secret="SUPER-SECRET-CAPTCHA",
    )
    summary = settings.safe_summary()
    rendered = repr(summary)
    for secret in (
        "SUPER-SECRET-PAYMENT-KEY",
        "SUPER-SECRET-S3",
        "verysecret",
        "SUPER-SECRET-CAPTCHA",
    ):
        assert secret not in rendered
    assert "sms_provider" in summary
    assert "funding_mode" in summary
    assert "ratelimit_fail_closed" in summary


def test_default_secret_set_still_catches_the_shipped_examples() -> None:
    """Prompt 00's safeguard must not have been weakened by the new fields."""
    assert len(DEFAULT_SECRET_VALUES) >= 14
    with pytest.raises(ConfigurationError):
        make_settings(**prod_kwargs(app_secret="changeme"))


def test_dev_environment_is_unconstrained() -> None:
    """Development must stay frictionless: no production-only requirements."""
    settings = make_settings(app_env=AppEnv.DEV)
    assert settings.is_production is False
    assert settings.sms_provider == "console"


def test_trusted_proxy_hops_defaults_to_no_proxy() -> None:
    """The safe default is "trust nothing": the header is then ignored entirely.

    Audit finding: the limiter read the left-most `X-Forwarded-For` entry with no
    configuration at all, so any client could mint a fresh rate-limit identity per
    request. The default must stay 0 (no proxy) so a directly exposed process is
    safe out of the box.
    """
    settings = make_settings()
    assert settings.trusted_proxy_hops == 0


@pytest.mark.parametrize("hops", [1, 2, 5])
def test_trusted_proxy_hops_accepts_realistic_chains(hops: int) -> None:
    assert make_settings(trusted_proxy_hops=hops).trusted_proxy_hops == hops


@pytest.mark.parametrize("bad", [-1, 11, "many"])
def test_trusted_proxy_hops_rejects_impossible_values(bad: object) -> None:
    """A negative or absurd hop count must fail at start-up, not at 3 a.m."""
    with pytest.raises(ValidationError):
        make_settings(trusted_proxy_hops=bad)


def test_trusted_proxy_hops_is_visible_in_the_safe_summary() -> None:
    """An operator must be able to see the effective trust model."""
    summary = make_settings(trusted_proxy_hops=2).safe_summary()
    assert summary["trusted_proxy_hops"] == 2
