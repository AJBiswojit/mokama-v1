"""Batch 19C-3 language dataset: inventory and the raw extraction layer (no services needed).

The raw layer is the untrusted provider output alone: does it pass the strict I3 parse? The
backend normalisation layer is executed in ``tests/integration/test_voice_language_dataset.py``.
"""

from __future__ import annotations

import json

import pytest
from app.modules.ai.voice_draft import parse_extraction

from tests.integration.voice_language_dataset import SCENARIOS, counts_by_language

ALLOWED_EVIDENCE = {
    "synthetic_contract_fixture",
    "deterministic_validation",
    "mocked_provider_output",
    "native_reviewed_example",
    "live_provider_evaluation",
}


def test_inventory_meets_the_brief_minimums() -> None:
    counts = counts_by_language()
    assert len(SCENARIOS) >= 20, len(SCENARIOS)
    assert counts.get("en", 0) >= 6 and counts.get("hi", 0) >= 6
    assert counts.get("or", 0) >= 6 and counts.get("mixed", 0) >= 2


def test_ids_are_unique_and_evidence_labels_are_honest() -> None:
    ids = [s.id for s in SCENARIOS]
    assert len(ids) == len(set(ids))
    labels = {s.evidence for s in SCENARIOS}
    assert labels <= ALLOWED_EVIDENCE
    # Nothing here is native-reviewed or a live-provider result; those classes are not claimed.
    assert "native_reviewed_example" not in labels
    assert "live_provider_evaluation" not in labels


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.id)
def test_raw_extraction_layer_matches_the_strict_contract(scenario: object) -> None:
    payload = json.loads(scenario.provider_output)  # type: ignore[attr-defined]
    extraction = parse_extraction(payload)
    assert (extraction is not None) is scenario.raw_valid  # type: ignore[attr-defined]
