"""Prompt 13 payment boundary and exact-accounting unit contracts."""

from __future__ import annotations

import datetime as dt

import pytest
from app.core.errors import ValidationFailed
from app.db.models.work import HourlySession, WorkDay
from app.modules.payments.ledger import PostingKind, exact_part_m_lines
from app.modules.payments.providers.mock import SyntheticMockProvider
from app.modules.payments.providers.protocol import (
    PaymentIntent,
    ProviderOutcome,
)
from app.modules.payments.schemas import ExternalDeclarationCreate, PayoutAccountStart
from app.modules.payments.service import _eligible_obligation, _event_payload, webhook_signature
from app.modules.scheduler.handlers import production_action_types
from app.modules.scheduler.manifest import BY_TYPE


def _intent(key: str) -> PaymentIntent:
    return PaymentIntent(key, "RELEASE", 2500, "INR", "mock-account", "test", "f" * 64)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("success", ProviderOutcome.ACCEPTED),
        ("reject", ProviderOutcome.REJECTED),
        ("timeout_before_submit", ProviderOutcome.REJECTED),
        ("timeout_uncertain", ProviderOutcome.UNKNOWN),
        ("success_lost_response", ProviderOutcome.LOST_RESPONSE),
        ("conflict", ProviderOutcome.REJECTED),
        ("unsupported", ProviderOutcome.UNSUPPORTED),
    ],
)
async def test_synthetic_provider_scenarios_are_explicit(
    scenario: str, expected: ProviderOutcome
) -> None:
    provider = SyntheticMockProvider({"operation-1": scenario})
    result = await provider.submit(_intent("operation-1"))
    assert result.outcome is expected


@pytest.mark.unit
async def test_synthetic_provider_replay_reference_and_lost_response_lookup() -> None:
    provider = SyntheticMockProvider({"same-key": "success_lost_response"})
    intent = _intent("same-key")
    first = await provider.submit(intent)
    second = await provider.submit(intent)
    assert first == second
    assert first.provider_reference is not None
    looked_up = await provider.lookup(first.provider_reference)
    assert looked_up.outcome is ProviderOutcome.ACCEPTED
    assert looked_up.response_code == "synthetic_acknowledgement"


@pytest.mark.unit
async def test_mock_acknowledgement_never_claims_economic_confirmation() -> None:
    provider = SyntheticMockProvider()
    result = await provider.submit(_intent("ack"))
    assert result.outcome is ProviderOutcome.ACCEPTED
    assert result.acknowledged_at is None


@pytest.mark.unit
def test_webhook_signature_binds_timestamp_environment_and_exact_raw_body() -> None:
    body = b'{"event_id":"evt-1","event_type":"payment.captured"}'
    signature = webhook_signature("secret", timestamp="1790000000", environment="test", body=body)
    assert signature != webhook_signature(
        "secret", timestamp="1790000001", environment="test", body=body
    )
    assert signature != webhook_signature(
        "secret", timestamp="1790000000", environment="dev", body=body
    )
    assert signature != webhook_signature(
        "secret", timestamp="1790000000", environment="test", body=body + b" "
    )


@pytest.mark.unit
def test_webhook_payload_is_allowlisted_and_integer_paise_only() -> None:
    assert (
        _event_payload({"event_id": "evt", "event_type": "payment.updated", "amount_paise": 1})[
            "amount_paise"
        ]
        == 1
    )
    with pytest.raises(ValidationFailed):
        _event_payload(
            {"event_id": "evt", "event_type": "payment.updated", "bank_account": "secret"}
        )
    with pytest.raises(ValidationFailed):
        _event_payload({"event_id": "evt", "event_type": "payment.updated", "amount_paise": 1.2})


@pytest.mark.unit
@pytest.mark.parametrize("value", ["9922334455", "abc@upi", "1234", "secret**"])
def test_payout_account_rejects_unmasked_identifiers(value: str) -> None:
    with pytest.raises(ValueError):
        PayoutAccountStart(payout_type="upi", masked_identifier=value)


@pytest.mark.unit
def test_external_declaration_accepts_only_masked_reference() -> None:
    assert ExternalDeclarationCreate(amount_paise=50, method="CASH").masked_reference is None
    with pytest.raises(ValueError):
        ExternalDeclarationCreate(
            amount_paise=50, method="EXTERNAL_UPI", masked_reference="secret@upi"
        )


@pytest.mark.unit
def test_part_m_ledger_mappings_are_exact_and_balanced() -> None:
    assert exact_part_m_lines(PostingKind.CAPTURE, amount_paise=100) == (
        type(exact_part_m_lines(PostingKind.CAPTURE, amount_paise=100)[0])(
            "EMPLOYER_PAID_IN", "debit", 100
        ),
        type(exact_part_m_lines(PostingKind.CAPTURE, amount_paise=100)[1])(
            "ESCROW_HELD", "credit", 100
        ),
    )
    release = exact_part_m_lines(PostingKind.RELEASE, amount_paise=101, fee_paise=1)
    assert [(line.account, line.direction, line.amount_paise) for line in release] == [
        ("ESCROW_HELD", "debit", 101),
        ("WORKER_PAYABLE", "credit", 100),
        ("PLATFORM_FEE", "credit", 1),
    ]
    assert [
        (line.account, line.direction)
        for line in exact_part_m_lines(PostingKind.PAYOUT, amount_paise=100)
    ] == [("WORKER_PAYABLE", "debit"), ("WORKER_PAID_OUT", "credit")]
    assert [
        (line.account, line.direction)
        for line in exact_part_m_lines(PostingKind.REFUND, amount_paise=100)
    ] == [("ESCROW_HELD", "debit"), ("EMPLOYER_REFUNDED", "credit")]
    assert [
        (line.account, line.direction, line.amount_paise)
        for line in exact_part_m_lines(PostingKind.GATEWAY_FEE, amount_paise=7)
    ] == [("GATEWAY_FEE", "debit", 7), ("PLATFORM_FEE_CLEARING", "credit", 7)]


@pytest.mark.unit
def test_part_m_ledger_rejects_speculative_or_non_integer_amounts() -> None:
    with pytest.raises(ValidationFailed):
        exact_part_m_lines(PostingKind.RELEASE, amount_paise=100, fee_paise=101)
    with pytest.raises(ValidationFailed):
        exact_part_m_lines(PostingKind.CAPTURE, amount_paise=100, fee_paise=1)
    with pytest.raises(ValidationFailed):
        exact_part_m_lines(PostingKind.PAYOUT, amount_paise=True)


@pytest.mark.unit
def test_record_only_needs_real_approved_work_evidence() -> None:
    placeholder = WorkDay(
        status="SCHEDULED",
        payment_state="NOT_DUE",
        agreed_wage_paise=5000,
        wage_adjustment_paise=0,
    )
    assert _eligible_obligation(placeholder) == 0
    approved = WorkDay(
        status="APPROVED",
        payment_state="DUE",
        agreed_wage_paise=5000,
        wage_adjustment_paise=0,
        approved_at=dt.datetime.now(dt.UTC),
        approved_by="employer",
        work_finished_at=dt.datetime.now(dt.UTC),
    )
    assert _eligible_obligation(approved) == 5000
    adjusted_without_prompt_15_evidence = WorkDay(
        status="APPROVED",
        payment_state="DUE",
        agreed_wage_paise=5000,
        wage_adjustment_paise=250,
        approved_at=dt.datetime.now(dt.UTC),
        approved_by="employer",
        work_finished_at=dt.datetime.now(dt.UTC),
    )
    assert _eligible_obligation(adjusted_without_prompt_15_evidence) == 0
    hourly_placeholder = HourlySession(
        status="SCHEDULED", payment_state="NOT_DUE", final_amount_paise=3000
    )
    assert _eligible_obligation(hourly_placeholder) == 0


@pytest.mark.unit
def test_external_declaration_expiry_is_the_only_new_payment_timer() -> None:
    """Preserve the baseline node ID; P13 expiry remains distinct from P14 reconcile."""
    assert "EXTERNAL_DECLARATION_EXPIRE" in production_action_types()
    assert BY_TYPE["EXTERNAL_DECLARATION_EXPIRE"].owner_prompt == "13"
    assert "RECONCILE" in production_action_types()
    assert BY_TYPE["RECONCILE"].owner_prompt == "14"
