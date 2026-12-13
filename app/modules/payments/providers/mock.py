"""Deterministic, process-local synthetic provider for dev/test only."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from app.core.uow import assert_no_active_transaction
from app.modules.payments.providers.protocol import (
    PaymentIntent,
    ProviderCapability,
    ProviderEvidence,
    ProviderOutcome,
)


class SyntheticMockProvider:
    """Deterministic fixtures; no network access and no real money movement.

    ``scenarios`` is injected by tests. Production construction is prohibited at
    the route boundary. A lost response is intentionally represented as UNKNOWN;
    a synthetic success followed by a lost response can only be resolved by a
    later status lookup against the same provider-reference fixture.
    """

    name = "mock"
    capabilities = frozenset(
        {
            ProviderCapability.ACCOUNT_ONBOARDING,
            ProviderCapability.PAYOUTS,
            ProviderCapability.STATUS_LOOKUP,
            ProviderCapability.WEBHOOKS,
        }
    )

    def __init__(self, scenarios: Mapping[str, str] | None = None) -> None:
        self._scenarios = dict(scenarios or {})
        self._references: dict[str, ProviderEvidence] = {}

    async def submit(self, intent: PaymentIntent) -> ProviderEvidence:
        assert_no_active_transaction("synthetic payment provider call")
        if intent.currency != "INR" or intent.amount_paise <= 0:
            return ProviderEvidence(ProviderOutcome.REJECTED, None, "invalid_intent")
        scenario = self._scenarios.get(intent.operation_key, "success")
        reference = "mock_" + hashlib.sha256(intent.operation_key.encode()).hexdigest()[:32]
        evidence = ProviderEvidence(
            ProviderOutcome.ACCEPTED,
            reference,
            "synthetic_acknowledgement",
            None,
        )
        if scenario == "unsupported":
            return ProviderEvidence(ProviderOutcome.UNSUPPORTED, None, "unsupported_capability")
        if scenario == "reject":
            return ProviderEvidence(ProviderOutcome.REJECTED, None, "synthetic_rejection")
        if scenario == "timeout_before_submit":
            return ProviderEvidence(
                ProviderOutcome.REJECTED, None, "known_pre_submit_timeout_no_effect"
            )
        if scenario == "timeout_uncertain":
            return ProviderEvidence(ProviderOutcome.UNKNOWN, None, "synthetic_timeout_unknown")
        if scenario == "success_lost_response":
            self._references[reference] = evidence
            return ProviderEvidence(ProviderOutcome.LOST_RESPONSE, reference, "response_lost")
        if scenario == "conflict":
            return ProviderEvidence(ProviderOutcome.REJECTED, reference, "conflicting_evidence")
        self._references[reference] = evidence
        return evidence

    async def lookup(self, provider_reference: str) -> ProviderEvidence:
        assert_no_active_transaction("synthetic payment status lookup")
        return self._references.get(
            provider_reference,
            ProviderEvidence(
                ProviderOutcome.UNKNOWN, provider_reference, "synthetic_status_unknown"
            ),
        )
