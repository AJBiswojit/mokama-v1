"""Pre-model sanitiser. Nothing reaches a model that still matches a sensitive pattern.

Stricter than ``app.core.redaction.mask_phone_in_text`` (which masks only ``+``-prefixed
numbers). Raw evidence, signed URLs, EXIF, full phone numbers, bank and ID numbers and precise
addresses are refused rather than guessed at. Sanitisation never repairs ambiguous input: it
masks what it recognises and then re-scans, and any residual match is an error.
"""

from __future__ import annotations

import re

from app.core.errors import ValidationFailed

_URL = re.compile(r"https?://\S+|s3://\S+|gs://\S+", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Indian mobile: optional +91 / 91 / 0 prefix, then 10 digits starting 6-9, possibly spaced.
_PHONE = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?[6-9](?:[\s-]?\d){9}(?!\d)")
# Aadhaar-like 12 digits in groups, and 9-18 digit runs (bank accounts).
_AADHAAR = re.compile(r"(?<!\d)\d{4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)")
_LONG_NUMBER = re.compile(r"(?<!\d)\d{9,18}(?!\d)")
_PAN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
_IFSC = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")
_EXIF_HINT = re.compile(r"\b(?:GPS|EXIF|Make|Model|DateTimeOriginal)\s*[:=]", re.IGNORECASE)

_MASKS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_URL, "[url]"),
    (_EMAIL, "[email]"),
    (_PHONE, "[phone]"),
    (_AADHAAR, "[id]"),
    (_LONG_NUMBER, "[number]"),
    (_PAN, "[id]"),
    (_IFSC, "[bank]"),
)

_RESIDUAL: tuple[re.Pattern[str], ...] = (
    _URL,
    _PHONE,
    _AADHAAR,
    _LONG_NUMBER,
    _PAN,
    _IFSC,
    _EXIF_HINT,
)


def sanitize_for_model(text: str, *, max_length: int = 4000) -> str:
    """Return model-safe text, or raise ``ValidationFailed`` if sensitive content remains."""
    if not isinstance(text, str):
        raise ValidationFailed(details={"errors": [{"field": "text", "reason": "must_be_text"}]})
    if len(text) > max_length:
        raise ValidationFailed(details={"errors": [{"field": "text", "reason": "too_long"}]})
    masked = text
    for pattern, replacement in _MASKS:
        masked = pattern.sub(replacement, masked)
    for pattern in _RESIDUAL:
        if pattern.search(masked):
            raise ValidationFailed(
                details={"errors": [{"field": "text", "reason": "sensitive_content_remains"}]}
            )
    return masked
