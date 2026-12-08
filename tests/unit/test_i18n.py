"""i18n catalogues: consistency, lookup, and honest fallbacks.

Part M requires ``en``/``hi``/``or`` text for every message. The translated
strings here are machine-generated and **not** native-reviewed - that is recorded
in ``docs/DECISIONS.md`` and repeated in the module docstring. What this module
*can* guarantee is that the three catalogues never drift apart, that lookup never
raises, and that an unknown language degrades to English instead of to a blank
string.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from app.core.i18n import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    CatalogueError,
    all_translations,
    catalogue_keys,
    catalogues,
    normalise_language,
    parse_accept_language,
    t,
)

MESSAGES_DIR = Path(__file__).resolve().parents[2] / "app" / "core" / "messages"

#: ``{name}`` style substitution slots used by ``t()``.
_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _placeholder_mismatches(loaded: dict[str, dict[str, str]]) -> list[str]:
    """Return one message per key whose placeholder set differs from English."""
    extracted = {
        language: {key: set(_PLACEHOLDER.findall(value)) for key, value in messages.items()}
        for language, messages in loaded.items()
    }
    reference = extracted[DEFAULT_LANGUAGE]
    problems: list[str] = []
    for language in SUPPORTED_LANGUAGES[1:]:
        for key, expected in reference.items():
            actual = extracted[language].get(key, set())
            if actual != expected:
                problems.append(
                    f"{language}:{key} uses placeholders {sorted(actual)}, "
                    f"English uses {sorted(expected)}"
                )
    return problems


def test_three_languages_are_shipped() -> None:
    assert SUPPORTED_LANGUAGES == ("en", "hi", "or")
    for language in SUPPORTED_LANGUAGES:
        assert (MESSAGES_DIR / f"{language}.json").is_file()


def test_every_catalogue_has_the_identical_key_set() -> None:
    """A key present in one language and missing in another is a product bug."""
    loaded = catalogues()
    reference = set(loaded["en"])
    for language in SUPPORTED_LANGUAGES[1:]:
        missing = reference - set(loaded[language])
        extra = set(loaded[language]) - reference
        assert not missing, f"{language} is missing: {sorted(missing)}"
        assert not extra, f"{language} has unknown keys: {sorted(extra)}"


def test_every_translation_uses_the_same_placeholders() -> None:
    """Identical keys are not enough: the *placeholders* must match too.

    A translation that drops ``{count}`` renders "3 attempts" as a sentence with a
    hole in it, and one that invents ``{n}`` raises at format time - in the user's
    language only, which is the hardest place to notice.
    """
    mismatches = _placeholder_mismatches(catalogues())
    assert not mismatches, "\n".join(mismatches)


def test_placeholder_comparison_actually_detects_a_drift() -> None:
    """Guards the guard: the catalogue check must not pass vacuously.

    No shipped message uses a placeholder *today*, so the test above would pass
    even if the comparison were broken. This pins the comparison itself against a
    synthetic pair of catalogues: one key with a dropped slot, one with an invented
    slot, and one that legitimately differs.
    """
    synthetic = {
        "en": {"a.ok": "fine", "b.count": "{count} attempts", "c.phone": "OTP to {phone}"},
        "hi": {"a.ok": "ठीक", "b.count": "प्रयास", "c.phone": "OTP {phone} {extra}"},
        "or": {"a.ok": "ଠିକ୍", "b.count": "{count} ପ୍ରୟାସ", "c.phone": "OTP {phone}"},
    }
    mismatches = _placeholder_mismatches(synthetic)
    assert len(mismatches) == 2, mismatches
    assert any("hi:b.count" in line for line in mismatches)
    assert any("hi:c.phone" in line for line in mismatches)


def test_no_catalogue_value_is_empty_or_identical_to_its_key() -> None:
    for language, messages in catalogues().items():
        for key, value in messages.items():
            assert value.strip(), f"{language}:{key} is empty"
            assert value != key, f"{language}:{key} was not translated"


def test_hindi_and_odia_are_not_copies_of_english() -> None:
    """Catches a well-meaning "translation" that is just the English text."""
    loaded = catalogues()
    for language in ("hi", "or"):
        same = [key for key in loaded["en"] if loaded[language][key] == loaded["en"][key]]
        assert len(same) <= 1, f"{language} appears untranslated for: {same[:5]}"


def test_non_english_catalogues_use_their_own_script() -> None:
    """Devanagari for Hindi, Odia script for Odia."""
    hindi = "".join(catalogues()["hi"].values())
    odia = "".join(catalogues()["or"].values())
    assert any("\u0900" <= char <= "\u097f" for char in hindi), "Hindi catalogue has no Devanagari"
    assert any("\u0b00" <= char <= "\u0b7f" for char in odia), "Odia catalogue has no Odia script"


def test_files_are_valid_json_with_the_expected_envelope() -> None:
    for language in SUPPORTED_LANGUAGES:
        payload = json.loads((MESSAGES_DIR / f"{language}.json").read_text(encoding="utf-8"))
        assert payload["language"] == language
        assert isinstance(payload["messages"], dict)


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_translation_returns_the_right_language(language: str) -> None:
    value = t("error.not_found", language)
    assert value == catalogues()[language]["error.not_found"]


def test_unknown_code_falls_back_to_the_key_itself() -> None:
    """Never raises on the error path: an untranslated string beats a crash."""
    assert t("error.does_not_exist", "hi") == "error.does_not_exist"


def test_missing_language_falls_back_to_english() -> None:
    assert t("error.not_found", "fr") == catalogues()["en"]["error.not_found"]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("hi", "hi"),
        ("hi-IN", "hi"),
        ("or-IN,or;q=0.9,en;q=0.8", "or"),
        ("en-GB", "en"),
        ("fr-FR", "en"),
        ("*", "en"),
        ("", "en"),
        (None, "en"),
        ("hi;q=0.9,or;q=0.95", "or"),
    ],
)
def test_accept_language_parsing(header: str | None, expected: str) -> None:
    assert parse_accept_language(header) == expected


def test_normalise_language_handles_regions_and_junk() -> None:
    assert normalise_language("or-IN") == "or"
    assert normalise_language("HI") == "hi"
    assert normalise_language("not a language") == DEFAULT_LANGUAGE


def test_interpolation_substitutes_parameters() -> None:
    # No shipped message takes parameters yet, so this exercises the helper
    # directly through a temporary key to prove the path works before Prompt 02+.
    from app.core.i18n import _SafeParams

    assert "{count} attempts".format_map(_SafeParams({"count": 3})) == "3 attempts"
    assert "{missing}".format_map(_SafeParams({})) == "{missing}"


def test_all_translations_returns_every_language() -> None:
    result = all_translations("error.not_found")
    assert set(result) == set(SUPPORTED_LANGUAGES)
    assert len(set(result.values())) == 3, "all three should differ"


def test_catalogue_keys_cover_every_language() -> None:
    keys = catalogue_keys()
    for language, messages in catalogues().items():
        assert set(messages) == set(keys), f"{language} is out of sync"


def test_catalogue_error_type_is_runtime_error() -> None:
    """A malformed catalogue is a build failure, not a request failure."""
    assert issubclass(CatalogueError, RuntimeError)
