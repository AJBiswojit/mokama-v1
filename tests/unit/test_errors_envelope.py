"""The Part B rule 11 envelope, now with the full ``AppError`` hierarchy.

The envelope is the contract every client codes against, so these tests assert
its *shape* strictly (no extra top-level keys, no missing fields) and assert that
the new hierarchy cannot widen it. They also assert the properties that make an
error safe to return to an anonymous caller: no internal detail, no secret, and a
``request_id`` on every failure.
"""

from __future__ import annotations

import pytest
from app.core import errors
from app.core.errors import (
    AppError,
    BadRequest,
    Conflict,
    ExternalCallInTransaction,
    Forbidden,
    IdempotencyConflict,
    IdempotencyInProgress,
    InvalidStateTransition,
    NotFound,
    ProviderError,
    RateLimited,
    RateLimitUnavailable,
    TransactionConflict,
    Unauthorized,
    ValidationFailed,
    error_envelope,
)

#: PROMPT_01 item 5 names these verbatim; a missing one is a scope regression.
REQUIRED_SUBCLASSES = {
    "ValidationFailed": ValidationFailed,
    "NotFound": NotFound,
    "Forbidden": Forbidden,
    "Unauthorized": Unauthorized,
    "Conflict": Conflict,
    "InvalidStateTransition": InvalidStateTransition,
    "RateLimited": RateLimited,
    "ProviderError": ProviderError,
    "IdempotencyConflict": IdempotencyConflict,
}


@pytest.mark.parametrize("name", sorted(REQUIRED_SUBCLASSES))
def test_required_subclass_is_an_app_error(name: str) -> None:
    cls = REQUIRED_SUBCLASSES[name]
    assert issubclass(cls, AppError)
    assert cls.code and isinstance(cls.code, str)
    assert 400 <= cls.http_status <= 599
    assert cls.message_code.startswith("error.")


def test_all_error_codes_are_unique() -> None:
    """Two errors sharing a code would be indistinguishable to a client."""
    codes = [
        value.code
        for value in vars(errors).values()
        if isinstance(value, type) and issubclass(value, AppError) and value is not AppError
    ]
    assert len(codes) == len(set(codes)), sorted(codes)


def test_every_app_error_has_a_catalogue_entry() -> None:
    """A code with no translation reaches an Odia-speaking user in English."""
    from app.core.i18n import catalogue_keys

    keys = catalogue_keys()
    missing = [
        value.message_code
        for value in vars(errors).values()
        if isinstance(value, type) and issubclass(value, AppError) and value is not AppError
        if value.message_code not in keys
    ]
    assert not missing, f"message codes with no catalogue entry: {missing}"


@pytest.mark.parametrize("cls", list(REQUIRED_SUBCLASSES.values()))
def test_envelope_shape_is_exact(cls: type[AppError]) -> None:
    envelope = cls().to_envelope(request_id="req-1")
    assert set(envelope) == {"error"}
    body = envelope["error"]
    assert set(body) >= {"code", "message", "details", "request_id"}
    assert body["code"] == cls.code
    assert body["request_id"] == "req-1"
    assert isinstance(body["details"], dict)
    assert isinstance(body["message"], str) and body["message"]


def test_standalone_envelope_matches_the_documented_shape() -> None:
    envelope = error_envelope(code="SOMETHING", message="Broke.", request_id="req-2")
    assert envelope == {
        "error": {
            "code": "SOMETHING",
            "message": "Broke.",
            "details": {},
            "request_id": "req-2",
        }
    }


def test_message_code_is_additive() -> None:
    """Clients reading ``code`` keep working; ``message_code`` is optional."""
    without = error_envelope(code="X", message="y", request_id="r")
    assert "message_code" not in without["error"]
    with_code = error_envelope(code="X", message="y", message_code="error.x", request_id="r")
    assert with_code["error"]["message_code"] == "error.x"


def test_request_id_defaults_to_the_context_value() -> None:
    from app.core.request_context import _REQUEST_ID_CTX

    token = _REQUEST_ID_CTX.set("from-context")
    try:
        assert error_envelope(code="X", message="y")["error"]["request_id"] == "from-context"
    finally:
        _REQUEST_ID_CTX.reset(token)
    assert error_envelope(code="X", message="y")["error"]["request_id"] == ""


def test_rate_limited_always_carries_retry_after() -> None:
    exc = RateLimited(retry_after=37)
    assert exc.headers["Retry-After"] == "37"
    assert exc.details["retry_after_seconds"] == 37
    assert exc.http_status == 429


def test_rate_limited_never_emits_zero_retry_after() -> None:
    """A zero Retry-After invites a hot-looping client."""
    assert RateLimited(retry_after=0).headers["Retry-After"] == "1"


def test_rate_limit_unavailable_is_503_with_retry_after() -> None:
    exc = RateLimitUnavailable()
    assert exc.http_status == 503
    assert exc.code == "RATE_LIMIT_UNAVAILABLE"
    assert int(exc.headers["Retry-After"]) >= 1


def test_idempotency_in_progress_is_retryable_and_distinct_from_conflict() -> None:
    """The difference is operationally important: one will succeed on retry."""
    in_progress = IdempotencyInProgress()
    conflict = IdempotencyConflict()
    assert in_progress.code != conflict.code
    assert "Retry-After" in in_progress.headers
    assert "Retry-After" not in conflict.headers
    assert in_progress.http_status == conflict.http_status == 409


def test_details_are_never_echoed_in_repr() -> None:
    """A detail can carry user input; repr ends up in logs."""
    exc = AppError("boom", details={"password": "hunter2"})
    assert "hunter2" not in repr(exc)
    assert "hunter2" in str(exc.details)  # available to the handler, by design


def test_default_messages_are_stable_and_human() -> None:
    for cls in REQUIRED_SUBCLASSES.values():
        message = cls().message
        assert message.endswith("."), f"{cls.__name__} default message should be a sentence"
        assert message[0].isupper()


def test_transaction_errors_are_500_not_4xx() -> None:
    """A boundary violation is our bug, not the caller's."""
    assert TransactionConflict().http_status == 500
    assert ExternalCallInTransaction().http_status == 500
    assert BadRequest().http_status == 400


def test_provider_error_carries_no_payload() -> None:
    exc = ProviderError("provider rejected the request")
    assert exc.details == {}
    assert exc.http_status == 502
