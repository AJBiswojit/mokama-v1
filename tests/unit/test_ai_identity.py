"""Prompt 19 §3: pure identity rules (no database)."""

from __future__ import annotations

import uuid
from typing import Any

from app.modules.ai.identity import intent_fingerprint, scoped_reservation_key

ACCOUNT = uuid.UUID("00000000-0000-4000-8000-00000000c001")
BASE: dict[str, Any] = {
    "feature": "job_parse",
    "provider": "sarvam",
    "model": "sarvam-105b",
    "resource": None,
    "text": "Need two masons",
    "params": {"max_output_tokens": 512},
}


def test_identical_request_has_identical_fingerprint() -> None:
    assert intent_fingerprint(**BASE) == intent_fingerprint(**BASE)


def test_every_identity_component_changes_the_fingerprint() -> None:
    reference = intent_fingerprint(**BASE)
    variants = {
        "text": {**BASE, "text": "Need three masons"},
        "feature": {**BASE, "feature": "dispute_summary"},
        "provider": {**BASE, "provider": "other"},
        "model": {**BASE, "model": "other-model"},
        "resource": {**BASE, "resource": "dispute:1"},
        "params": {**BASE, "params": {"max_output_tokens": 256}},
    }
    for name, kwargs in variants.items():
        assert intent_fingerprint(**kwargs) != reference, name


def test_fingerprint_is_sha256_hex_and_does_not_contain_the_text() -> None:
    digest = intent_fingerprint(**BASE)
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
    assert "masons" not in digest


def test_scoped_key_separates_accounts_and_features_and_hides_the_raw_key() -> None:
    other = uuid.UUID("00000000-0000-4000-8000-00000000c002")
    a = scoped_reservation_key(account=ACCOUNT, feature="job_parse", client_key="k-1")
    assert a != scoped_reservation_key(account=other, feature="job_parse", client_key="k-1")
    assert a != scoped_reservation_key(account=ACCOUNT, feature="stt", client_key="k-1")
    assert a != scoped_reservation_key(account=ACCOUNT, feature="job_parse", client_key="k-2")
    assert "k-1" not in a
    assert len(a) == 64
