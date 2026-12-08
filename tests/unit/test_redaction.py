"""Redaction of diagnostics returned by the unauthenticated ``/readyz``.

Found during the pre-merge review: a connection error made ``/readyz`` return the
internal host and port of the database/Redis
(``Error while reading from 10.20.30.41:6379``). Passwords were never leaked -
both drivers mask them - but private topology was. These tests pin the fix, and
the absence of a regression on the other classes of secret.
"""

from __future__ import annotations

import pytest
from app.core.redaction import MASK, MAX_DETAIL_LENGTH, redact_diagnostic

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "message",
    [
        "Error while reading from 10.20.30.41:6379 : (104, 'Connection reset by peer')",
        "Connect call failed ('10.20.30.40', 5432)",
        "could not connect to 192.168.1.50:5432",
        "Error connecting to db-primary.internal:5432",
        "redis-primary.prod.svc.cluster.local:6379 refused",
    ],
)
def test_internal_topology_is_masked(message: str) -> None:
    redacted = redact_diagnostic(message)
    for leak in (
        "10.20.30.41",
        "10.20.30.40",
        "192.168.1.50",
        "db-primary.internal",
        "cluster.local",
    ):
        assert leak not in redacted, f"{leak!r} survived redaction: {redacted!r}"
    assert MASK in redacted


@pytest.mark.parametrize(
    "message",
    [
        "postgresql+asyncpg://app:SuperSecret@db.internal:5432/mokama",
        "redis://:SuperSecret@cache.internal:6379/1",
        "connection failed: password=SuperSecret host=db",
        "AUTH failed for token: abc123def456",
    ],
)
def test_credentials_are_masked(message: str) -> None:
    redacted = redact_diagnostic(message)
    assert "SuperSecret" not in redacted
    assert "abc123def456" not in redacted
    assert MASK in redacted


def test_loopback_stays_readable() -> None:
    """Masking localhost would make readiness output useless without adding safety."""
    assert "127.0.0.1:5432" in redact_diagnostic("cannot connect to 127.0.0.1:5432")
    assert "localhost:6379" in redact_diagnostic("localhost:6379 refused")


def test_harmless_messages_are_preserved() -> None:
    """Bounded timeouts, version strings and plain errors must survive intact."""
    for message in (
        "timed out after 2.0s",
        'database "no_such_db" does not exist',
        "Redis 6.2.14 reachable",
        "[Errno 111] Connect call failed",
    ):
        assert redact_diagnostic(message) == message


def test_output_is_single_line_and_bounded() -> None:
    redacted = redact_diagnostic("first line\nsecond line with 10.9.8.7:5432\n" + "x" * 5000)
    assert "\n" not in redacted
    assert len(redacted) <= MAX_DETAIL_LENGTH


def test_empty_and_whitespace_input_is_safe() -> None:
    assert redact_diagnostic("") == ""
    assert redact_diagnostic("   \n  ") == ""


def test_redaction_never_raises_on_odd_input() -> None:
    """This runs on the readiness path: a crash here would take down the probe."""
    for weird in ("::::", "://", "1.2.3.4:notaport", "@:@", "\x00\x01"):
        assert isinstance(redact_diagnostic(weird), str)


@pytest.mark.parametrize(
    "message",
    [
        "Error while reading from 127.0.0.1:50513 : (104, 'Connection reset by peer')",
        "localhost:12345 refused",
        "127.0.0.1:16379 refused",
    ],
)
def test_dynamic_or_non_standard_ports_are_masked_even_on_loopback(message: str) -> None:
    """A dynamic port still describes the deployment, even on loopback.

    Regression: the first version of the fix kept all loopback addresses intact,
    so ``127.0.0.1:50513`` (an ephemeral port) survived in the readiness body.
    """
    redacted = redact_diagnostic(message)
    assert "50513" not in redacted
    assert "12345" not in redacted
    assert "16379" not in redacted
    assert MASK in redacted


@pytest.mark.parametrize(
    "message,expected",
    [
        ("cannot connect to 127.0.0.1:5432", "127.0.0.1:5432"),
        ("localhost:6379 refused", "localhost:6379"),
    ],
)
def test_well_known_ports_on_loopback_remain_readable(message: str, expected: str) -> None:
    assert expected in redact_diagnostic(message)
