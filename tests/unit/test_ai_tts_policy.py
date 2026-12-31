"""Pure policy checks for private text-to-speech (Prompt 19, Batch 19C-2, owner decision D-19-M).

No database and no network. These pin the rules that the integration tests then exercise against
real PostgreSQL, Redis and HTTP: the keyed cache digest, the refusal of contact details in outgoing
text, exact per-character accounting, the verified price record, the 30-day retention ceiling, the
explicit source registry, and the idempotent, symlink-safe storage deletion.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import pathlib
import uuid

import pytest
from app.core.errors import ValidationFailed
from app.modules.ai import tts_cache, tts_sources
from app.modules.ai.pricing import (
    IST,
    BillingUnit,
    Feature,
    PriceUnavailableError,
    require_admissible,
    sarvam_bulbul_v3_tts_versions,
    tts_cost_micro_inr,
)
from app.modules.ai.sarvam.contract import TTS_APPROVED_SPEAKERS, TTS_MAX_CHARS
from app.modules.users.storage import LocalStorage, new_key

SECRET = b"synthetic-tts-secret-not-real-000000000000"
ACCOUNT = uuid.UUID("00000000-0000-4000-8000-000000000001")
SOURCE = uuid.UUID("00000000-0000-4000-8000-000000000002")
VERIFIED = dt.date(2026, 12, 29)


def _source(**overrides: object) -> tts_cache.CacheSource:
    base = tts_cache.CacheSource(
        kind="notification",
        source_id=SOURCE,
        text_sha256=hashlib.sha256(b"synthetic text").hexdigest(),
        locale="hi",
        provider_language="hi-IN",
        template_version=1,
    )
    return dataclasses.replace(base, **overrides)  # type: ignore[arg-type]


def _digest(**overrides: object) -> str:
    kwargs: dict[str, object] = {
        "account": ACCOUNT,
        "source": _source(),
        "speaker": "shubh",
        "model": "bulbul:v3",
        "sample_rate_hz": 22050,
    }
    kwargs.update(overrides)
    return tts_cache.cache_digest(SECRET, **kwargs)  # type: ignore[arg-type]


# ---- cache digest: keyed, deterministic, sensitive to every identity field -------------------


def test_digest_is_deterministic_and_64_hex() -> None:
    first = _digest()
    assert first == _digest()
    assert len(first) == 64
    assert all(c in "0123456789abcdef" for c in first)


def test_digest_is_keyed_so_a_guess_cannot_be_confirmed_without_the_secret() -> None:
    other_secret = b"another-synthetic-secret-not-real-0000000"
    assert (
        tts_cache.cache_digest(
            other_secret,
            account=ACCOUNT,
            source=_source(),
            speaker="shubh",
            model="bulbul:v3",
            sample_rate_hz=22050,
        )
        != _digest()
    )


@pytest.mark.parametrize(
    "change",
    [
        {"account": uuid.uuid4()},
        {"source": _source(source_id=uuid.uuid4())},
        {"source": _source(text_sha256=hashlib.sha256(b"other").hexdigest())},
        {"source": _source(locale="or", provider_language="od-IN")},
        {"source": _source(template_version=2)},
        {"speaker": "aditya"},
        {"model": "bulbul:v4-flash"},
        {"sample_rate_hz": 24000},
    ],
)
def test_digest_changes_with_every_identity_field(change: dict[str, object]) -> None:
    assert _digest(**change) != _digest()


# ---- source text: only reviewed, speakable text reaches the provider ------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "x" * (TTS_MAX_CHARS + 1),
        "bell\x07 ring",
        "call 9876543210 now",
        "कॉल +919876543210",
    ],
)
def test_speakable_text_refuses_bounds_control_characters_and_contact_details(text: str) -> None:
    with pytest.raises(tts_sources.SourceRefusedError):
        tts_sources._speakable_text(text)


def test_speakable_text_accepts_ordinary_reviewed_text_unchanged() -> None:
    text = "Request accepted. Your booking is confirmed for 10 January."
    assert tts_sources._speakable_text(text) == text


def test_only_the_notification_source_kind_is_registered() -> None:
    assert set(tts_sources.RESOLVERS) == {"notification"}


# ---- exact accounting and the verified price record ---------------------------------------


def test_tts_cost_is_exact_per_character_at_three_rupees_per_thousand() -> None:
    (price,) = sarvam_bulbul_v3_tts_versions(verified_on=VERIFIED)
    assert tts_cost_micro_inr(price, characters=1) == 3_000
    assert tts_cost_micro_inr(price, characters=1_000) == 3_000_000
    assert tts_cost_micro_inr(price, characters=2_500) == 7_500_000


def test_tts_price_record_is_the_verified_pay_as_you_go_version() -> None:
    (price,) = sarvam_bulbul_v3_tts_versions(verified_on=VERIFIED)
    assert price.provider == "sarvam"
    assert price.model == "bulbul:v3"
    assert price.feature is Feature.TTS
    assert price.billing_unit is BillingUnit.PER_THOUSAND_CHARS
    assert price.currency == "INR"
    assert price.rate_micro_inr == 3_000_000
    assert price.expires_at is None
    assert price.source_url == "https://docs.sarvam.ai/api/getting-started/pricing"


def test_tts_price_is_admissible_on_its_verification_day_and_stale_after_d19j_window() -> None:
    (price,) = sarvam_bulbul_v3_tts_versions(verified_on=VERIFIED)
    require_admissible(price, dt.datetime(2026, 12, 29, 12, 0, tzinfo=IST))
    # D-19-J: stale at 00:00 IST on the 90th day after verification (2027-03-29).
    with pytest.raises(PriceUnavailableError):
        require_admissible(price, dt.datetime(2027, 3, 29, 0, 0, tzinfo=IST))


def test_tts_is_billed_at_the_monthly_tts_allocation_not_a_new_budget() -> None:
    from app.modules.ai.pricing import FEATURE_BUDGET_MICRO_INR

    assert FEATURE_BUDGET_MICRO_INR[Feature.TTS] == 800 * 1_000_000


# ---- retention ceiling and speaker -------------------------------------------------------


def test_retention_is_at_most_thirty_days() -> None:
    assert dt.timedelta(days=30) == tts_cache.RETENTION


def test_speaker_is_the_only_approved_contract_speaker() -> None:
    assert frozenset({"shubh"}) == TTS_APPROVED_SPEAKERS


# ---- storage deletion: idempotent, validated, symlink-safe ---------------------------------


async def test_local_delete_is_idempotent_for_missing_objects(tmp_path: pathlib.Path) -> None:
    storage = LocalStorage(SECRET.decode(), tmp_path / "root")
    key = new_key("final")
    await storage.delete_final(key)  # never existed: success
    await storage.put_final(key, b"synthetic-object")
    await storage.delete_final(key)
    await storage.delete_final(key)  # already gone: success
    with pytest.raises(FileNotFoundError):
        await storage.read(key, limit=10)


async def test_local_delete_refuses_keys_outside_final_and_malformed_identities(
    tmp_path: pathlib.Path,
) -> None:
    storage = LocalStorage(SECRET.decode(), tmp_path / "root")
    for bad in ("staging/" + "a" * 64, "final/../../etc", "final/" + "Z" * 64, "../final/x"):
        with pytest.raises(ValidationFailed):
            await storage.delete_final(bad)


async def test_local_delete_removes_a_planted_link_and_never_its_target(
    tmp_path: pathlib.Path,
) -> None:
    storage = LocalStorage(SECRET.decode(), tmp_path / "root")
    key = new_key("final")
    await storage.put_final(key, b"seed")  # creates the final/ directory
    outside = tmp_path / "evidence.txt"
    outside.write_bytes(b"original evidence")
    name = key.split("/", 1)[1]
    target_path = tmp_path / "root" / "final" / name
    target_path.unlink()
    target_path.symlink_to(outside)

    await storage.delete_final(key)

    assert outside.read_bytes() == b"original evidence"  # the target survives
    assert not target_path.is_symlink()  # the link itself is removed
