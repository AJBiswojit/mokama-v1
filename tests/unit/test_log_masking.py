"""Structured log masking: nested, recursive, and end-to-end through structlog.

Owner correction 5 requires that logging redact secrets, OTPs, authorization
headers, phone numbers, DSNs and credentials **including nested structured
data**. :mod:`tests.unit.test_redaction` covers the string scrubber that Prompt 00
shipped; this module covers the recursive processor Prompt 01 adds and proves it
runs inside the real logging pipeline (not merely as a function nobody calls).
"""

from __future__ import annotations

import io
import json
from collections.abc import Mapping

import pytest
import structlog
from app.core.config import AppEnv, PaymentMode, Settings, StorageBackend
from app.core.logging import configure_logging, get_logger
from app.core.redaction import (
    REDACTED,
    redact_event_dict,
    redact_url,
    redact_value,
)

SECRETS = [
    "hunter2",
    "Bearer eyJhbGciOiJIUzI1NiJ9.secret",
    "123456",
    "9876543210",
    "s3cret-db-pass",
    "SUPER-SECRET-KEY",
]


def _prod_settings() -> Settings:
    """A production configuration with every safeguard satisfied."""
    overrides: dict[str, object] = {
        "app_env": AppEnv.PROD,
        "app_secret": "p" * 40,
        "jwt_secrets": ["j" * 40],
        "otp_hmac_secret": "o" * 40,
        "payment_mode": PaymentMode.RECORD_ONLY,
        "storage_backend": StorageBackend.S3,
        "s3_bucket": "b",
        "sms_provider": "msg91",
        "allowed_origins": ["https://mokama.in"],
    }
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def _redact_mapping(value: Mapping[str, object]) -> dict[str, object]:
    """``redact_value`` is typed to return ``object``; assert the shape here."""
    result = redact_value(value)
    assert isinstance(result, dict)
    return result


def _capture(event: dict[str, object]) -> str:
    """Render one event through the configured production logging pipeline."""
    buffer = io.StringIO()
    configure_logging(_prod_settings(), stream=buffer)
    get_logger("masking-test").info("probe", **event)
    return buffer.getvalue()


# --- recursive redaction ---------------------------------------------------


def test_top_level_credentials_are_removed() -> None:
    result = redact_value(
        {
            "password": "hunter2",
            "authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.secret",
            "api_key": "SUPER-SECRET-KEY",
            "token": "abcdef",
        }
    )
    assert result == {
        "password": REDACTED,
        "authorization": REDACTED,
        "api_key": REDACTED,
        "token": REDACTED,
    }


def test_nested_structures_are_redacted() -> None:
    """The case a naive top-level filter misses."""
    event = {
        "request": {
            "headers": {"authorization": "Bearer abc", "accept": "application/json"},
            "user": {"phone": "+919876543210", "profile": {"otp": "123456"}},
        },
        "list": [{"secret": "hunter2"}, {"safe": "value"}],
    }
    result = _redact_mapping(event)
    rendered = repr(result)
    for secret in SECRETS:
        assert secret not in rendered, f"{secret} leaked"
    request_payload = result["request"]
    assert isinstance(request_payload, dict)
    headers = request_payload["headers"]
    assert isinstance(headers, dict)
    assert headers["accept"] == "application/json"
    rows = result["list"]
    assert isinstance(rows, list)
    assert rows[1] == {"safe": "value"}


def test_phone_numbers_are_masked_not_erased() -> None:
    """Support still needs to identify the number a user means."""
    result = _redact_mapping({"phone": "+919876543210", "message": "OTP sent to +919876543210"})
    assert result["phone"] == "+91********10"
    message = result["message"]
    assert isinstance(message, str)
    assert "+91********10" in message


def test_dsn_credentials_and_hosts_are_scrubbed() -> None:
    result = redact_value(
        {"dsn": "postgresql+asyncpg://mokama:s3cret-db-pass@10.0.0.5:5432/mokama_dev"}
    )
    rendered = repr(result)
    assert "s3cret-db-pass" not in rendered
    assert "10.0.0.5" not in rendered


def test_key_name_variants_are_all_matched() -> None:
    """``apiKey``, ``api-key`` and ``API_KEY`` are the same field."""
    for key in ("apiKey", "api-key", "API_KEY", "APIKEY", "Api_Key"):
        assert _redact_mapping({key: "SUPER-SECRET-KEY"}) == {key: REDACTED}, key


def test_provider_specific_secret_names_are_caught_by_suffix() -> None:
    for key in ("razorpay_webhook_secret", "s3_secret_key", "refresh_token", "new_password"):
        assert _redact_mapping({key: "SUPER-SECRET-KEY"}) == {key: REDACTED}, key


def test_non_sensitive_fields_survive() -> None:
    event = {
        "request_id": "req-1",
        "status": 409,
        "route": "/api/v1/jobs/{job_id}/requests",
        "elapsed_ms": 12.5,
        "attempt": 2,
        "error_type": "IdempotencyConflict",
    }
    assert redact_value(event) == event


def test_exception_objects_keep_their_type_but_lose_their_message() -> None:
    exc = ConnectionError("could not connect to 10.20.30.41:6379 with password hunter2")
    result = _redact_mapping({"exc": exc})
    rendered = repr(result)
    assert "ConnectionError" in rendered
    assert "hunter2" not in rendered
    assert "10.20.30.41" not in rendered


def test_deeply_nested_structures_are_cut_off() -> None:
    """A pathological structure must not hang the logger."""
    event: dict[str, object] = {"value": "deep"}
    for _ in range(20):
        event = {"nested": event}
    rendered = repr(redact_value(event))
    assert REDACTED in rendered


def test_redaction_is_idempotent() -> None:
    event = {"password": "x", "phone": "+919876543210", "nested": {"otp": "123456"}}
    once = _redact_mapping(event)
    assert _redact_mapping(once) == once


def test_redact_event_dict_mutates_in_place() -> None:
    event = {"password": "hunter2", "keep": 1}
    returned = redact_event_dict(event)
    assert returned is event
    assert event == {"password": REDACTED, "keep": 1}


def test_url_credentials_and_query_secrets_are_removed() -> None:
    assert "password" not in redact_url("https://user:hunter2@example.com/x")
    assert redact_url("/reset?token=abcdef123") == "/reset?token=<redacted>"
    # Harmless query parameters survive, or pagination URLs become useless.
    assert redact_url("/api/v1/jobs?limit=20&cursor=abc") == "/api/v1/jobs?limit=20&cursor=abc"


def test_timestamps_are_not_mistaken_for_host_ports() -> None:
    """A regression that would make every log line undatable."""
    from app.core.redaction import redact_diagnostic

    assert redact_diagnostic("2026-12-08T09:14:51.711355Z") == "2026-12-08T09:14:51.711355Z"


# --- end-to-end through structlog -----------------------------------------


def test_masking_runs_in_the_real_logging_pipeline() -> None:
    output = _capture(
        {
            "password": "hunter2",
            "authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.secret",
            "phone": "+919876543210",
            "nested": {"otp": "123456", "dsn": "redis://:s3cret-db-pass@10.0.0.5:6379/0"},
        }
    )
    for secret in SECRETS:
        assert secret not in output, f"{secret} reached the log"
    assert "probe" in output, "the event itself must still be present"


def test_stdio_loggers_are_masked_too() -> None:
    """A third-party library logging through stdlib must not bypass masking."""
    import logging

    buffer = io.StringIO()
    configure_logging(_prod_settings(), stream=buffer)
    logging.getLogger("some.library").warning(
        "login failed for %s with password %s", "+919876543210", "hunter2"
    )
    output = buffer.getvalue()
    assert "hunter2" not in output
    assert "9876543210" not in output


def test_exception_tracebacks_are_scrubbed() -> None:
    buffer = io.StringIO()
    configure_logging(_prod_settings(), stream=buffer)
    try:
        raise RuntimeError("failed to reach 10.20.30.41:6379 with token hunter2")
    except RuntimeError:
        get_logger("masking-test").exception("boom", phone="+919876543210")
    output = buffer.getvalue()
    assert "hunter2" not in output
    assert "10.20.30.41" not in output
    assert "9876543210" not in output
    assert "RuntimeError" in output, "the traceback must remain useful"


def test_json_output_is_parseable_after_masking() -> None:
    """Masking must not corrupt the JSON envelope."""
    import json

    output = _capture({"password": "hunter2", "nested": {"otp": "123456"}})
    payload = json.loads(output.strip())
    assert payload["event"] == "probe"
    assert payload["password"] == REDACTED
    assert payload["nested"]["otp"] == REDACTED


@pytest.mark.parametrize("level", ["info", "warning", "error"])
def test_masking_applies_at_every_level(level: str) -> None:
    buffer = io.StringIO()
    configure_logging(_prod_settings(), stream=buffer)
    getattr(get_logger("masking-test"), level)("probe", password="hunter2")
    assert "hunter2" not in buffer.getvalue()


def test_request_id_survives_masking() -> None:
    """Correlation must not be collateral damage."""
    buffer = io.StringIO()
    configure_logging(_prod_settings(), stream=buffer)
    structlog.contextvars.bind_contextvars(request_id="req-abc")
    try:
        get_logger("masking-test").info("probe", password="hunter2")
    finally:
        structlog.contextvars.unbind_contextvars("request_id")
    assert "req-abc" in buffer.getvalue()


# --- Pydantic validation inputs (final audit item 6) -----------------------


def test_pydantic_validation_input_values_never_reach_a_log() -> None:
    """The offending value in a validation error is user input, not diagnostics.

    Pydantic records the raw submitted value under ``input``. For a request body
    that can be a password or an OTP, so logging ``exc.errors()`` would leak it.
    """
    from app.core.redaction import redact_event_dict
    from pydantic import BaseModel, ValidationError

    class Payload(BaseModel):
        otp: str
        limit: int

    # Constructed through ``model_validate`` so the bad type is a runtime input,
    # not a static error - mypy must stay authoritative over this file.
    with pytest.raises(ValidationError) as excinfo:
        Payload.model_validate({"otp": "483920", "limit": "not-a-number"})
    event: dict[str, object] = {"event": "validation_failed", "errors": excinfo.value.errors()}
    redact_event_dict(event)
    rendered = json.dumps(event, default=str)

    assert "not-a-number" not in rendered
    assert "483920" not in rendered
    # Non-sensitive diagnostics survive: support must be able to see *which* field.
    assert "limit" in rendered
    assert "int_parsing" in rendered


def test_pydantic_exception_str_is_scrubbed_in_a_log() -> None:
    """``str(ValidationError)`` also embeds ``input_value=...``."""
    import json as _json

    from app.core.redaction import redact_event_dict
    from pydantic import BaseModel, ValidationError

    class Payload(BaseModel):
        limit: int

    with pytest.raises(ValidationError) as excinfo:
        Payload.model_validate({"limit": "secret-value-123"})
    event: dict[str, object] = {"exc": excinfo.value}
    redact_event_dict(event)
    assert "secret-value-123" not in _json.dumps(event, default=str)


def test_an_ordinary_input_field_is_not_over_redacted() -> None:
    """The rule is scoped to validation-error records, not to the key name."""
    from app.core.redaction import redact_event_dict

    event: dict[str, object] = {"input": "hello", "loc": 1}
    redact_event_dict(event)
    assert event["input"] == "hello"
