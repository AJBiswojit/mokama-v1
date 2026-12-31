"""Request identity for AI admission (Prompt 19 §3).

Two derived, privacy-safe identities are used for accounting and replay:

* ``scoped_reservation_key``: a client idempotency key is scoped to the authenticated account and
  feature before it reaches the database. Two accounts that choose the same raw key never share a
  reservation, and the raw key is never stored.
* ``intent_fingerprint``: SHA-256 over the canonical JSON of the normalised request: feature,
  provider, model, the business resource (when there is one), the sanitised text and the generation
  parameters. The digest is stored with the reservation, so a key replayed for a different request
  is refused even when feature, provider, model, attempt count and worst-case bound all match.

Neither value contains raw text, audio, transcripts or personal data. The text is hashed only.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import Any

IDENTITY_VERSION = "v1"


def scoped_reservation_key(*, account: uuid.UUID, feature: str, client_key: str) -> str:
    material = f"{IDENTITY_VERSION}|{account}|{feature}|{client_key}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def intent_fingerprint(
    *,
    feature: str,
    provider: str,
    model: str,
    resource: str | None,
    text: str,
    params: Mapping[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "v": IDENTITY_VERSION,
            "feature": feature,
            "provider": provider,
            "model": model,
            "resource": resource,
            "text": text,
            "params": dict(params),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
