"""Safe, typed failure classification for provider calls.

Only a failure that proves the request was never written to the wire is ``NOT_SENT``.
Every other outcome, including timeouts, lost responses, HTTP errors, malformed bodies,
oversized bodies, missing usage and cancellation after submission, is ``UNKNOWN``: the
provider may have executed and charged. Callers keep an UNKNOWN reservation protected and
never retry it blindly.

Exceptions carry only a stable kind and, where safe, an HTTP status and Retry-After. They
never carry request or response bodies, headers, keys or transcripts.
"""

from __future__ import annotations

from enum import StrEnum


class Billing(StrEnum):
    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"


class FailureKind(StrEnum):
    # Proven before submission (NOT_SENT).
    DNS_OR_CONNECT = "dns_or_connect"
    CONNECT_TIMEOUT = "connect_timeout"
    POOL_TIMEOUT = "pool_timeout"
    INPUT_REFUSED = "input_refused"
    DEADLINE_BEFORE_SEND = "deadline_before_send"
    # After submission may have started (UNKNOWN).
    WRITE_FAILED = "write_failed"
    WRITE_TIMEOUT = "write_timeout"
    READ_TIMEOUT = "read_timeout"
    LOST_RESPONSE = "lost_response"
    AUTHENTICATION = "authentication"
    INSUFFICIENT_CREDITS = "insufficient_credits"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"
    REJECTED = "rejected"
    MALFORMED_RESPONSE = "malformed_response"
    OVERSIZED_RESPONSE = "oversized_response"
    MISSING_USAGE = "missing_usage"
    UNEXPECTED_CHARGE = "unexpected_charge"


_NOT_SENT_KINDS = frozenset(
    {
        FailureKind.DNS_OR_CONNECT,
        FailureKind.CONNECT_TIMEOUT,
        FailureKind.POOL_TIMEOUT,
        FailureKind.INPUT_REFUSED,
        FailureKind.DEADLINE_BEFORE_SEND,
    }
)


class ProviderFailureError(Exception):
    """A classified provider failure. ``str()`` is the stable kind only."""

    def __init__(
        self,
        kind: FailureKind,
        *,
        http_status: int | None = None,
        retry_after: int | None = None,
    ) -> None:
        self.kind = kind
        self.billing = Billing.NOT_SENT if kind in _NOT_SENT_KINDS else Billing.UNKNOWN
        self.http_status = http_status
        self.retry_after = retry_after
        super().__init__(kind.value)

    @property
    def proven_not_sent(self) -> bool:
        return self.billing is Billing.NOT_SENT


def classify_status(status: int, retry_after: int | None) -> ProviderFailureError:
    """Map a received non-success status. Always UNKNOWN: a response means work may have run."""
    if status == 401 or status == 403:
        kind = FailureKind.AUTHENTICATION
    elif status == 402:
        kind = FailureKind.INSUFFICIENT_CREDITS
    elif status == 429:
        kind = FailureKind.RATE_LIMITED
    elif 500 <= status <= 599:
        kind = FailureKind.SERVER_ERROR
    else:
        kind = FailureKind.REJECTED
    return ProviderFailureError(kind, http_status=status, retry_after=retry_after)


__all__ = ["Billing", "FailureKind", "ProviderFailureError", "classify_status"]
