"""Operator provisioning of verified AI price versions (Prompt 19 §2).

This is the only supported write path for ``ai_price_versions``. Runtime roles have no INSERT
privilege on that table, and no request path ever creates a price.

Rules enforced here:

- Prices come only from a named, reviewed catalogue in code. No free-form rates.
- ``verified_on`` is an explicit operator input and may not be later than the current IST date,
  so an unverified or future-dated verification cannot be recorded as verified.
- An existing version for the same provider, model, feature and start is never overwritten.
  The identical version is reported as ``unchanged``; a different one is refused.
- Overlapping windows are refused by the database trigger and mapped to a conflict.
- Every provisioned row writes an append-only audit record in the same transaction.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any, Final

from sqlalchemy.exc import IntegrityError

from app.core.uow import TransactionSession
from app.modules.admin_auth.audit import audit
from app.modules.ai import repository
from app.modules.ai.pricing import (
    IST,
    PriceConflictError,
    PriceVersion,
    PriceVersionInvalidError,
    sarvam_saaras_v4_stt_versions,
)

CATALOGUES: Final[dict[str, Callable[..., list[PriceVersion]]]] = {
    "sarvam-saaras-v4-stt-payg": sarvam_saaras_v4_stt_versions,
}

_COMPARED = (
    "provider",
    "model",
    "feature",
    "billing_unit",
    "currency",
    "effective_from",
    "expires_at",
    "source_url",
    "input_rate_micro_inr",
    "cached_input_rate_micro_inr",
    "output_rate_micro_inr",
    "rate_micro_inr",
)


def _fields(version: PriceVersion) -> tuple[Any, ...]:
    return tuple(getattr(version, name) for name in _COMPARED)


def catalogue_versions(catalogue: str, *, verified_on: dt.date) -> list[PriceVersion]:
    builder = CATALOGUES.get(catalogue)
    if builder is None:
        raise PriceVersionInvalidError("unknown_catalogue")
    return builder(verified_on=verified_on)


async def provision_catalogue(
    session: TransactionSession,
    *,
    catalogue: str,
    verified_on: dt.date,
    now: dt.datetime,
    reason: str,
) -> list[dict[str, str]]:
    """Provision every version of a catalogue inside the caller's transaction.

    Returns one entry per version: ``state`` is ``provisioned`` or ``unchanged``.
    """
    if now.tzinfo is None:
        raise PriceVersionInvalidError("clock_value_must_be_aware")
    if not 1 <= len(reason.strip()) <= 200:
        raise PriceVersionInvalidError("reason_required")
    if verified_on > now.astimezone(IST).date():
        raise PriceVersionInvalidError("verified_on_in_future")
    results: list[dict[str, str]] = []
    for version in catalogue_versions(catalogue, verified_on=verified_on):
        existing = await repository.price_versions_for(
            session,
            provider=version.provider,
            model=version.model,
            feature=version.feature.value,
        )
        same_start = [row for row in existing if row.effective_from == version.effective_from]
        if same_start:
            if _fields(same_start[0]) == _fields(version):
                results.append({"state": "unchanged", "price_version_id": same_start[0].version_id})
                continue
            # History is never rewritten. A different version for the same start is refused.
            raise PriceConflictError("price_history_immutable")
        try:
            async with session.raw.begin_nested():
                row_id = await repository.insert_price_version(session, version)
        except IntegrityError as exc:
            # 23514 overlap (trigger) or 23505 duplicate start (concurrent provisioner).
            raise PriceConflictError("overlapping_price_versions") from exc
        audit(
            session,
            actor=None,
            action="ai.price_version.provisioned",
            entity="ai_price_version",
            target=row_id,
            now=now,
            reason=reason.strip(),
            after={
                "catalogue": catalogue,
                "provider": version.provider,
                "model": version.model,
                "feature": version.feature.value,
                "effective_from": version.effective_from.isoformat(),
                "expires_at": version.expires_at.isoformat() if version.expires_at else None,
                "verified_on": version.verified_on.isoformat(),
                "source_url": version.source_url,
                "rate_micro_inr": version.rate_micro_inr,
            },
        )
        results.append({"state": "provisioned", "price_version_id": str(row_id)})
    return results


__all__ = ["CATALOGUES", "catalogue_versions", "provision_catalogue"]
