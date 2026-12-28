"""Prompt 17 pure adjudication arithmetic and decision coherence (no DB)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.core.errors import ValidationFailed
from app.db.models.disputes import Dispute
from app.db.models.payments import EscrowTranche
from app.modules.disputes.schemas import AdminDecide
from app.modules.disputes.service import (
    Snapshot,
    TrancheBasis,
    _intent_hash,
    _validate_decision,
    compute_allocations,
    decision_worker_pct,
)


def _tranche(available: int, *, captured: int | None = None) -> TrancheBasis:
    tranche = EscrowTranche(
        id=uuid.uuid4(),
        assignment_id=uuid.uuid4(),
        payment_mode="ESCROW",
        kind="day",
        amount_paise=captured if captured is not None else available,
    )
    return TrancheBasis(
        tranche=tranche,
        captured=captured if captured is not None else available,
        confirmed_worker=0,
        committed_worker=0,
        confirmed_employer=0,
        committed_employer=0,
    )


def _escrow_snapshot(
    tranches: list[TrancheBasis], *, floor_remaining: int, eligible: int, floor: int = 0
) -> Snapshot:
    return Snapshot(
        basis="ESCROW",
        assignment=None,  # type: ignore[arg-type]
        unit=None,
        unit_type="work_day",
        gross=eligible + floor_remaining,
        floor=floor,
        tranches=tranches,
        worker_secured=0,
        available_total=sum(t.available for t in tranches),
        floor_remaining=floor_remaining,
        eligible_total=eligible,
    )


def _body(**overrides: Any) -> AdminDecide:
    values: dict[str, Any] = {
        "decision": "SPLIT",
        "split_worker_pct": 50,
        "decision_note": "Reviewed both statements and the attendance record.",
        "evidence_assessment": "Clock record supports partial attendance.",
    }
    values.update(overrides)
    return AdminDecide(**values)


def _dispute() -> tuple[Dispute, uuid.UUID, uuid.UUID]:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    dispute = Dispute(
        kind="FINANCIAL",
        scope_type="work_day",
        raised_by=worker,
        raised_by_role="worker",
        against_user_id=employer,
        category="wrong_amount",
        description="Worker disputes the amount paid for the completed day.",
    )
    return dispute, worker, employer


def test_split_rounds_worker_half_up_first_and_conserves() -> None:
    snapshot = _escrow_snapshot([_tranche(100_001)], floor_remaining=0, eligible=100_001)
    rows, aggregates, _exposure = compute_allocations(snapshot, 50)
    assert aggregates["worker_new"] == 50_001  # HALF_UP(100001 * 50%)
    assert aggregates["employer"] == 50_000
    assert rows[0]["worker_new_paise"] + rows[0]["employer_refund_paise"] == 100_001


def test_protected_floor_is_never_part_of_the_split() -> None:
    # OD-4 example: 100000 captured, 60000 protected, 40000 contested, 50% split.
    snapshot = _escrow_snapshot(
        [_tranche(100_000)], floor_remaining=60_000, eligible=40_000, floor=60_000
    )
    rows, aggregates, exposure = compute_allocations(snapshot, 50)
    assert aggregates["worker_new"] == 80_000
    assert aggregates["employer"] == 20_000
    assert rows[0]["protected_paise"] == 60_000
    assert exposure == 100_000


def test_multi_tranche_fill_conserves_unit_totals() -> None:
    snapshot = _escrow_snapshot(
        [_tranche(40_000), _tranche(40_000)],
        floor_remaining=60_000,
        eligible=20_000,
        floor=60_000,
    )
    rows, aggregates, _exposure = compute_allocations(snapshot, 50)
    assert aggregates["worker_new"] == 70_000
    assert aggregates["employer"] == 10_000
    assert sum(r["worker_new_paise"] for r in rows) == 70_000
    assert sum(r["employer_refund_paise"] for r in rows) == 10_000
    for row in rows:
        assert row["protected_paise"] + row["eligible_paise"] <= row["available_paise"]


def test_unfunded_floor_shortfall_is_outstanding_not_reallocated() -> None:
    snapshot = _escrow_snapshot(
        [_tranche(10_000)], floor_remaining=10_000, eligible=0, floor=90_000
    )
    _rows, aggregates, _exposure = compute_allocations(snapshot, 100)
    assert aggregates["worker_new"] == 10_000
    assert aggregates["outstanding"] == 80_000


def test_decision_worker_pct_matrix() -> None:
    assert (
        decision_worker_pct("FAVOUR_WORKER", _body(decision="FAVOUR_WORKER", split_worker_pct=None))
        == 100
    )
    assert (
        decision_worker_pct(
            "FAVOUR_EMPLOYER", _body(decision="FAVOUR_EMPLOYER", split_worker_pct=None)
        )
        == 0
    )
    assert decision_worker_pct("SPLIT", _body(split_worker_pct=70)) == 70
    neutral = _body(decision="NEUTRAL", split_worker_pct=None, neutral_worker_pct=30)
    assert decision_worker_pct("NEUTRAL", neutral) == 30


def test_neutral_requires_explicit_pct_when_money_adjudicable() -> None:
    dispute, _worker, _employer = _dispute()
    snapshot = _escrow_snapshot([_tranche(10_000)], floor_remaining=0, eligible=10_000)
    with pytest.raises(ValidationFailed):
        _validate_decision(dispute, snapshot, _body(decision="NEUTRAL", split_worker_pct=None))


def test_neutral_cannot_attribute_fault() -> None:
    dispute, worker, _employer = _dispute()
    snapshot = _escrow_snapshot([_tranche(10_000)], floor_remaining=0, eligible=10_000)
    with pytest.raises(ValidationFailed):
        _validate_decision(
            dispute,
            snapshot,
            _body(
                decision="NEUTRAL",
                split_worker_pct=None,
                neutral_worker_pct=50,
                fault_attributed_to_user_id=worker,
            ),
        )


def test_favour_fault_must_target_the_loser_side() -> None:
    dispute, worker, employer = _dispute()
    snapshot = _escrow_snapshot([_tranche(10_000)], floor_remaining=0, eligible=10_000)
    with pytest.raises(ValidationFailed):
        _validate_decision(
            dispute,
            snapshot,
            _body(
                decision="FAVOUR_WORKER",
                split_worker_pct=None,
                fault_attributed_to_user_id=worker,
            ),
        )
    finding, fault = _validate_decision(
        dispute,
        snapshot,
        _body(
            decision="FAVOUR_WORKER",
            split_worker_pct=None,
            fault_attributed_to_user_id=employer,
        ),
    )
    assert finding == "fault" and fault == str(employer)


def test_fault_must_be_a_party_and_no_fault_is_explicit() -> None:
    dispute, _worker, _employer = _dispute()
    snapshot = _escrow_snapshot([_tranche(10_000)], floor_remaining=0, eligible=10_000)
    with pytest.raises(ValidationFailed):
        _validate_decision(
            dispute,
            snapshot,
            _body(fault_attributed_to_user_id=uuid.uuid4()),
        )
    finding, fault = _validate_decision(dispute, snapshot, _body())
    assert finding == "no_fault" and fault is None


def test_split_pct_only_for_split() -> None:
    dispute, _worker, _employer = _dispute()
    snapshot = _escrow_snapshot([_tranche(10_000)], floor_remaining=0, eligible=10_000)
    with pytest.raises(ValidationFailed):
        _validate_decision(dispute, snapshot, _body(decision="FAVOUR_WORKER"))


def test_record_only_worker_new_is_outstanding_entitlement() -> None:
    snapshot = Snapshot(
        basis="RECORD_ONLY",
        assignment=None,  # type: ignore[arg-type]
        unit=None,
        unit_type="work_day",
        gross=60_000,
        floor=0,
        record=None,
        worker_secured=0,
        available_total=60_000,
        floor_remaining=0,
        eligible_total=60_000,
    )
    rows, aggregates, exposure = compute_allocations(snapshot, 50)
    assert aggregates["worker_new"] == 30_000
    assert aggregates["employer"] == 30_000
    assert aggregates["outstanding"] == 30_000
    assert rows[0]["worker_new_paise"] + rows[0]["employer_refund_paise"] == 60_000
    assert exposure == 60_000


def test_intent_hash_distinguishes_conflicting_replays() -> None:
    first = _intent_hash(_body(split_worker_pct=50), "no_fault")
    same = _intent_hash(_body(split_worker_pct=50), "no_fault")
    different = _intent_hash(_body(split_worker_pct=60), "no_fault")
    assert first == same != different


def test_irregular_paise_amounts_round_half_up_once_at_unit_level() -> None:
    # 101 paise eligible at 50%: HALF_UP worker share 51, employer remainder 50.
    snapshot = _escrow_snapshot([_tranche(201)], floor_remaining=100, eligible=101, floor=100)
    _rows, aggregates, _exposure = compute_allocations(snapshot, 50)
    assert aggregates["worker_new"] == 151
    assert aggregates["employer"] == 50
    # A single eligible paise at 50% rounds to the worker (0.5 -> 1 HALF_UP).
    snapshot = _escrow_snapshot([_tranche(2)], floor_remaining=1, eligible=1, floor=1)
    _rows, aggregates, _exposure = compute_allocations(snapshot, 50)
    assert aggregates["worker_new"] == 2
    assert aggregates["employer"] == 0
    # Zero eligible principal adjudicates nothing.
    snapshot = _escrow_snapshot([_tranche(0)], floor_remaining=0, eligible=0, floor=0)
    rows, aggregates, exposure = compute_allocations(snapshot, 50)
    assert aggregates["worker_new"] == 0 and aggregates["employer"] == 0
    assert rows[0]["worker_new_paise"] == 0 and exposure == 0


def test_tranche_granularity_cannot_manipulate_rounding() -> None:
    # The same logical allocation (floor 100, eligible 101 of 201 captured)
    # split across different tranche shapes conserves identical totals:
    # rounding happens once on the unit-level eligible amount.
    def totals(parts: list[int]) -> tuple[int, int]:
        snapshot = _escrow_snapshot(
            [_tranche(p) for p in parts], floor_remaining=100, eligible=101, floor=100
        )
        _rows, aggregates, _exposure = compute_allocations(snapshot, 50)
        return aggregates["worker_new"], aggregates["employer"]

    assert totals([201]) == (151, 50)
    assert totals([60, 141]) == (151, 50)
    assert totals([67, 67, 67]) == (151, 50)
    assert totals([1, 1, 1, 198]) == (151, 50)
