"""Message catalogues for English, Hindi and Odia.

Part C4: "``Accept-Language`` header or the user's saved language"; notification
templates for ``en``, ``hi``, ``or`` exist in Prompt 07. This module covers the
*core* surface only - error and validation codes - so that a 4xx body is
already translatable before any user-facing feature exists.

Deliberate limits:

* Catalogues are **not** a translation service. The Hindi and Odia strings are
  machine-generated and have **not** been reviewed by a native speaker; Part M
  requires real Odisha translations before pilot, and ``docs/DECISIONS.md``
  records this as outstanding.
* A missing key falls back to English, then to the key itself. It never raises
  on the request path - an error handler that throws while building an error
  body is worse than an untranslated message.
* Catalogues are loaded once at import and treated as immutable.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

#: Supported languages, in preference order when a request is ambiguous.
SUPPORTED_LANGUAGES: tuple[str, ...] = ("en", "hi", "or")

#: Language used when the client asks for something unsupported.
DEFAULT_LANGUAGE = "en"

#: Sentinels that mean "let the server decide" (RFC 9110).
_LANGUAGE_WILDCARDS = frozenset({"*", ""})

_MESSAGES_DIR = Path(__file__).parent / "messages"


class CatalogueError(RuntimeError):
    """Raised at import when a shipped catalogue is malformed.

    This is a build-time problem, not a request-time one: a missing or
    inconsistent catalogue must fail the test suite, never a user's request.
    """


def _load(name: str) -> dict[str, str]:
    path = _MESSAGES_DIR / f"{name}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:  # pragma: no cover - packaging error
        raise CatalogueError(f"missing message catalogue: {path}") from exc
    messages: dict[str, str] = payload["messages"]
    if messages.get("__language__"):  # pragma: no cover - defensive
        raise CatalogueError("catalogue must not contain a __language__ message")
    return messages


@lru_cache(maxsize=1)
def catalogues() -> dict[str, dict[str, str]]:
    """All catalogues keyed by language tag."""
    return {language: _load(language) for language in SUPPORTED_LANGUAGES}


@lru_cache(maxsize=1)
def catalogue_keys() -> frozenset[str]:
    """Every message key. Used by the consistency test."""
    loaded = catalogues()
    keys: set[str] = set()
    for messages in loaded.values():
        keys.update(messages)
    return frozenset(keys)


def normalise_language(value: str | None) -> str:
    """Resolve a language tag to a supported one.

    Handles the shapes a browser actually sends: ``hi``, ``hi-IN``, ``or-IN,
    en;q=0.8`` (only the first tag is used; quality factors beyond picking the
    top entry would need a full parser and buy nothing here).
    """
    if not value:
        return DEFAULT_LANGUAGE
    first = value.split(",")[0].strip().split(";")[0].strip().lower()
    if first in _LANGUAGE_WILDCARDS:
        return DEFAULT_LANGUAGE
    if first in SUPPORTED_LANGUAGES:
        return first
    base = first.split("-")[0]
    return base if base in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def parse_accept_language(header: str | None) -> str:
    """Pick the best supported language from an ``Accept-Language`` header.

    Honours ``q=`` ordering for the simple case of a list of alternatives.
    """
    if not header:
        return DEFAULT_LANGUAGE
    candidates: list[tuple[float, int, str]] = []
    for position, chunk in enumerate(header.split(",")):
        parts = chunk.strip().split(";")
        tag = parts[0].strip().lower()
        if not tag:
            continue
        quality = 1.0
        for parameter in parts[1:]:
            parameter = parameter.strip()
            if parameter.startswith("q="):
                try:
                    quality = float(parameter[2:])
                except ValueError:
                    quality = 0.0
        candidates.append((quality, -position, tag))
    for _quality, _position, tag in sorted(candidates, reverse=True):
        resolved = normalise_language(tag)
        if resolved != DEFAULT_LANGUAGE or tag.split("-")[0] in SUPPORTED_LANGUAGES:
            return resolved
    return DEFAULT_LANGUAGE


def t(code: str, lang: str | None = None, /, **params: Any) -> str:
    """Translate ``code`` into ``lang``.

    Parameters are interpolated with :meth:`str.format_map` against a
    ``defaultdict``-like mapping, so an unknown placeholder is left visible
    (``{name}``) instead of raising ``KeyError`` mid-response.
    """
    language = normalise_language(lang)
    loaded = catalogues()
    template = loaded[language].get(code) or loaded[DEFAULT_LANGUAGE].get(code) or code
    if not params:
        return template
    try:
        return template.format_map(_SafeParams(params))
    except (IndexError, ValueError):
        # A malformed template must not break the response path.
        return template


class _SafeParams(dict[str, Any]):
    """``format_map`` mapping that leaves unknown placeholders untouched."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def all_translations(code: str) -> dict[str, str]:
    """Return ``code`` in every supported language (for clients that cache)."""
    loaded = catalogues()
    return {language: loaded[language].get(code, code) for language in SUPPORTED_LANGUAGES}
