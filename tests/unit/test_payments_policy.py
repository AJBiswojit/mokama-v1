"""Prompt 14/15 financial-terms snapshot validation (pure policy).

Historical snapshots predating the no-show policy keys stay valid; corrupt
present values are refused rather than reinterpreted.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.core.errors import Conflict
from app.modules.payments.policy import FINANCIAL_KEYS, validate_terms

pytestmark = pytest.mark.unit


def _valid_offer() -> dict[str, Any]:
    offer: dict[str, Any] = dict.fromkeys(FINANCIAL_KEYS, 1)
    offer.update(
        {
            "financial_terms_version": 1,
            "worker_commission_bps": 0,
            "platform_fee_bps": 0,
            "gateway_fee_payer": "platform",
            "no_show_declare_seconds": 14400,
            "no_show_reminder_seconds": 7200,
        }
    )
    return offer


def test_validate_terms_accepts_complete_snapshot() -> None:
    validate_terms(_valid_offer())


def test_validate_terms_accepts_historical_snapshot_without_no_show_keys() -> None:
    offer = _valid_offer()
    del offer["no_show_declare_seconds"]
    del offer["no_show_reminder_seconds"]
    validate_terms(offer)


def test_validate_terms_still_requires_core_financial_keys() -> None:
    offer = _valid_offer()
    del offer["hold_buffer_days"]
    with pytest.raises(Conflict) as raised:
        validate_terms(offer)
    assert raised.value.details["reason"] == "legacy_financial_terms_missing"


@pytest.mark.parametrize("corrupt", [True, "14400", 30, 90000, 18.5])
def test_validate_terms_refuses_corrupt_no_show_policy(corrupt: Any) -> None:
    offer = _valid_offer()
    offer["no_show_declare_seconds"] = corrupt
    with pytest.raises(Conflict) as raised:
        validate_terms(offer)
    assert raised.value.details["reason"] == "unsupported_financial_terms"
