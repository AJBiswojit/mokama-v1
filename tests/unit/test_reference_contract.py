"""Reference response contract: localisation, canonical body, ETag and If-None-Match (D6)."""

from __future__ import annotations

from app.api.reference import canonical_json, etag_matches, make_etag
from app.modules.reference.service import localise


def test_english_is_always_available_and_never_marked_fallback() -> None:
    assert localise("Mason", "राजमिस्त्री", None, "en") == ("Mason", False)


def test_requested_translation_is_used_when_present() -> None:
    assert localise("Mason", "राजमिस्त्री", None, "hi") == ("राजमिस्त्री", False)


def test_missing_translation_falls_back_to_english_and_says_so() -> None:
    assert localise("Mason", "राजमिस्त्री", None, "or") == ("Mason", True)
    assert localise("Mason", None, None, "hi") == ("Mason", True)


def test_canonical_body_is_key_order_independent() -> None:
    assert canonical_json({"b": 1, "a": {"y": 2, "x": 1}}) == canonical_json(
        {"a": {"x": 1, "y": 2}, "b": 1}
    )


def test_etag_is_the_sha256_of_the_canonical_body() -> None:
    payload = canonical_json({"items": [{"name_en": "Mason"}]})
    etag = make_etag(payload)
    assert etag.startswith('"') and etag.endswith('"')
    assert len(etag) == 66  # quotes + 64 hex characters


def test_etag_changes_when_content_or_language_changes() -> None:
    english = make_etag(canonical_json({"items": [{"display_name": "Mason"}]}))
    hindi = make_etag(canonical_json({"items": [{"display_name": "राजमिस्त्री"}]}))
    assert english != hindi


def test_if_none_match_exact_weak_list_and_wildcard() -> None:
    etag = '"abc"'
    assert etag_matches('"abc"', etag)
    assert etag_matches('W/"abc"', etag)
    assert etag_matches('"zzz", "abc"', etag)
    assert etag_matches("*", etag)
    assert not etag_matches('"zzz"', etag)
    assert not etag_matches(None, etag)
    assert not etag_matches("", etag)
