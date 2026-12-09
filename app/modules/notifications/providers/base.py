"""Minimal outbound adapter protocol shared by approved notification channels."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class SubmissionResult:
    """Provider response: acceptance is never evidence of handset delivery."""

    accepted: bool
    provider_name: str
    provider_message_id: str | None = None
    retryable: bool = False
    retry_after_seconds: int | None = None
    uncertain: bool = False
    error_code: str | None = None


class ProviderFailureError(Exception):
    """Safe provider outcome classification; message text is never persisted."""

    def __init__(self, code: str, *, retryable: bool, uncertain: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.uncertain = uncertain


class DeliveryAdapter(Protocol):
    """Adapter receives one transient recipient and durable operation identity."""

    provider_name: str
    test_only: bool
    timeout_seconds: int

    async def estimate_cost_paise(self, *, channel: str, body: str) -> int | None: ...

    async def submit(
        self,
        *,
        channel: str,
        recipient: str,
        title: str,
        body: str,
        operation_key: str,
    ) -> SubmissionResult: ...


@dataclass(frozen=True, slots=True)
class VerifiedReceipt:
    """Receipt parsed and authenticated by a provider-specific verifier boundary."""

    provider_name: str
    provider_event_id: str
    operation_key: str
    provider_message_id: str
    recipient_binding_hash: str | None
    outcome: str
    occurred_at: dt.datetime


class ReceiptVerifier(Protocol):
    """Provider-specific callback authentication, unavailable until provider approval."""

    provider_name: str

    async def verify(self, headers: dict[str, str], raw_body: bytes) -> VerifiedReceipt: ...


class DisabledProvider:
    """Fail-closed placeholder; never reports a fabricated delivery success."""

    provider_name = "disabled"
    test_only = False
    timeout_seconds = 0

    async def estimate_cost_paise(self, *, channel: str, body: str) -> int | None:
        return None

    async def submit(
        self,
        *,
        channel: str,
        recipient: str,
        title: str,
        body: str,
        operation_key: str,
    ) -> SubmissionResult:
        raise ProviderFailureError("provider_unconfigured", retryable=False)
