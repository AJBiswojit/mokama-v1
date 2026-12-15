"""Deterministic, process-local synthetic provider for dev/test only."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path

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

    def __init__(
        self,
        scenarios: Mapping[str, str] | None = None,
        *,
        state_path: Path | None = None,
    ) -> None:
        self._scenarios = dict(scenarios or {})
        # Optional file-backed state belongs to the synthetic provider harness,
        # not the application database. It lets tests destroy/recreate this
        # adapter while preserving externally accepted synthetic evidence.
        self._state_path = Path(state_path) if state_path is not None else None
        self._references: dict[str, ProviderEvidence] = {}
        self._operation_references: dict[str, str] = {}
        self._operation_results: dict[str, ProviderEvidence] = {}
        self.submission_calls = 0
        self.logical_effects = 0
        if self._state_path is not None and self._state_path.exists():
            self._load_state()

    def _load_state(self) -> None:
        assert self._state_path is not None
        data = json.loads(self._state_path.read_text(encoding="utf-8"))
        self.submission_calls = int(data["submission_calls"])
        self.logical_effects = int(data["logical_effects"])
        self._operation_references = {
            str(key): str(value) for key, value in data["operation_references"].items()
        }
        self._operation_results = {
            str(key): ProviderEvidence(
                ProviderOutcome(item["outcome"]),
                item["provider_reference"],
                str(item["response_code"]),
                None,
            )
            for key, item in data["operation_results"].items()
        }
        self._references = {
            str(reference): ProviderEvidence(
                ProviderOutcome(item["outcome"]),
                str(reference),
                str(item["response_code"]),
                None,
            )
            for reference, item in data["references"].items()
        }

    def _save_state(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format": 1,
            "submission_calls": self.submission_calls,
            "logical_effects": self.logical_effects,
            "operation_references": self._operation_references,
            "operation_results": {
                operation_key: {
                    "outcome": evidence.outcome.value,
                    "provider_reference": evidence.provider_reference,
                    "response_code": evidence.response_code,
                }
                for operation_key, evidence in self._operation_results.items()
            },
            "references": {
                reference: {
                    "outcome": evidence.outcome.value,
                    "response_code": evidence.response_code,
                }
                for reference, evidence in self._references.items()
            },
        }
        fd, temporary = tempfile.mkstemp(
            prefix=f".{self._state_path.name}.", dir=self._state_path.parent
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._state_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def reference_for_operation(self, operation_key: str) -> str | None:
        """Synthetic harness lookup for recovery after local response loss."""
        return self._operation_references.get(operation_key)

    async def submit(self, intent: PaymentIntent) -> ProviderEvidence:
        assert_no_active_transaction("synthetic payment provider call")
        if intent.currency != "INR" or intent.amount_paise <= 0:
            return ProviderEvidence(ProviderOutcome.REJECTED, None, "invalid_intent")
        self.submission_calls += 1
        reference = "mock_" + hashlib.sha256(intent.operation_key.encode()).hexdigest()[:32]
        previous_result = self._operation_results.get(intent.operation_key)
        if previous_result is not None:
            self._save_state()
            return previous_result

        scenario = self._scenarios.get(intent.operation_key, "success")
        evidence = ProviderEvidence(
            ProviderOutcome.ACCEPTED,
            reference,
            "synthetic_acknowledgement",
            None,
        )
        if scenario == "unsupported":
            result = ProviderEvidence(ProviderOutcome.UNSUPPORTED, None, "unsupported_capability")
        elif scenario == "reject":
            result = ProviderEvidence(ProviderOutcome.REJECTED, None, "synthetic_rejection")
        elif scenario == "timeout_before_submit":
            result = ProviderEvidence(
                ProviderOutcome.REJECTED, None, "known_pre_submit_timeout_no_effect"
            )
        elif scenario == "timeout_uncertain":
            result = ProviderEvidence(ProviderOutcome.UNKNOWN, None, "synthetic_timeout_unknown")
        elif scenario == "conflict":
            result = ProviderEvidence(ProviderOutcome.REJECTED, reference, "conflicting_evidence")
        else:
            # Both ordinary synthetic acceptance and lost-response acceptance
            # persist independently of any later application database commit.
            self._references[reference] = evidence
            self._operation_references[intent.operation_key] = reference
            self.logical_effects += 1
            if scenario == "success_lost_response":
                result = ProviderEvidence(ProviderOutcome.LOST_RESPONSE, reference, "response_lost")
            else:
                result = evidence
        self._operation_results[intent.operation_key] = result
        self._save_state()
        return result

    async def lookup(self, provider_reference: str) -> ProviderEvidence:
        assert_no_active_transaction("synthetic payment status lookup")
        return self._references.get(
            provider_reference,
            ProviderEvidence(
                ProviderOutcome.UNKNOWN, provider_reference, "synthetic_status_unknown"
            ),
        )
