"""Typed payment-provider boundary; acknowledgements are never settlement proof."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Protocol


class ProviderCapability(enum.StrEnum):
    ACCOUNT_ONBOARDING = "account_onboarding"
    PAYOUTS = "payouts"
    STATUS_LOOKUP = "status_lookup"
    WEBHOOKS = "webhooks"
    ORDERS = "orders"
    HOLDS = "holds"
    TRANSACTIONS = "transactions"


class ProviderOutcome(enum.StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    LOST_RESPONSE = "lost_response"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class PaymentIntent:
    operation_key: str
    kind: str
    amount_paise: int
    currency: str
    provider_account_id: str
    environment: str
    fingerprint: str


@dataclass(frozen=True, slots=True)
class ProviderEvidence:
    outcome: ProviderOutcome
    provider_reference: str | None
    response_code: str
    acknowledged_at: str | None = None


class PaymentProvider(Protocol):
    """Only normalized provider evidence crosses this boundary."""

    name: str
    capabilities: frozenset[ProviderCapability]

    async def submit(self, intent: PaymentIntent) -> ProviderEvidence: ...

    async def lookup(self, provider_reference: str) -> ProviderEvidence: ...
