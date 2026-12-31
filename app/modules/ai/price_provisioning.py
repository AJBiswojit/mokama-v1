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

Lifecycle (owner decision D-19-J). Price rows are never edited. A version is ended early only by
an append-only closure, and the successor starts at the same instant:

- ``reverify_price``: the same rates with a newer ``verified_on``. Rates must match exactly.
- ``replace_price``: a successor with different rates, synthetic in tests and catalogue-defined in
  production.
- ``suspend_price``: a closure with no successor. New admissions are refused until a replacement
  or reverification starts.

Each action needs the operator path: owner credentials, an interactive confirmation, and an audit
row. Replacement and reverification never start in the past, and a predecessor can be closed once.
Existing reservations, attempts and money keep their original price version identity.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable
from typing import Any, Final

from sqlalchemy.exc import IntegrityError, NoResultFound

from app.core.uow import TransactionSession
from app.modules.admin_auth.audit import audit
from app.modules.ai import repository
from app.modules.ai.pricing import (
    IST,
    PriceConflictError,
    PriceVersion,
    PriceVersionInvalidError,
    sarvam_bulbul_v3_tts_versions,
    sarvam_saaras_v4_stt_versions,
)

CATALOGUES: Final[dict[str, Callable[..., list[PriceVersion]]]] = {
    "sarvam-saaras-v4-stt-payg": sarvam_saaras_v4_stt_versions,
    "sarvam-bulbul-v3-tts-payg": sarvam_bulbul_v3_tts_versions,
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


def _rate_identity(version: PriceVersion) -> tuple[Any, ...]:
    """Every compared field except the window start: a reverification moves the start to ``now``."""
    return tuple(getattr(version, name) for name in _COMPARED if name != "effective_from")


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


def _check_action_inputs(now: dt.datetime, reason: str) -> str:
    if now.tzinfo is None:
        raise PriceVersionInvalidError("clock_value_must_be_aware")
    cleaned = reason.strip()
    if not 1 <= len(cleaned) <= 200:
        raise PriceVersionInvalidError("reason_required")
    return cleaned


async def _predecessor(session: TransactionSession, predecessor_id: uuid.UUID) -> Any:
    try:
        return await repository.price_row(session, predecessor_id)
    except NoResultFound as exc:
        raise PriceVersionInvalidError("unknown_price_version") from exc


async def _close_and_insert(
    session: TransactionSession,
    *,
    predecessor_id: uuid.UUID,
    successor: PriceVersion | None,
    at: dt.datetime,
    reason: str,
) -> uuid.UUID | None:
    """Close the predecessor at ``at`` and (optionally) insert its successor starting at ``at``.

    One caller transaction. The closure and the successor are written under a savepoint, so a
    refused step leaves nothing behind, and the database trigger refuses any overlap.
    """
    try:
        async with session.raw.begin_nested():
            await repository.insert_price_closure(
                session,
                price_version_id=predecessor_id,
                effective_until=at,
                reason=reason,
            )
            if successor is None:
                return None
            return await repository.insert_price_version(session, successor)
    except IntegrityError as exc:
        message = str(exc.orig)
        if "pk_ai_price_closures" in message:
            raise PriceConflictError("price_already_closed") from exc
        raise PriceConflictError("overlapping_price_versions") from exc


async def replace_price(
    session: TransactionSession,
    *,
    predecessor_id: uuid.UUID,
    successor: PriceVersion,
    now: dt.datetime,
    reason: str,
) -> dict[str, str]:
    """Replace a price with a successor that starts at ``successor.effective_from``."""
    cleaned = _check_action_inputs(now, reason)
    if successor.effective_from < now:
        raise PriceVersionInvalidError("replacement_cannot_start_in_past")
    if successor.verified_on > now.astimezone(IST).date():
        raise PriceVersionInvalidError("verified_on_in_future")
    predecessor = await _predecessor(session, predecessor_id)
    if (predecessor.provider, predecessor.model, predecessor.feature) != (
        successor.provider,
        successor.model,
        successor.feature,
    ):
        raise PriceVersionInvalidError("successor_must_match_predecessor_key")
    row_id = await _close_and_insert(
        session,
        predecessor_id=predecessor_id,
        successor=successor,
        at=successor.effective_from,
        reason=cleaned,
    )
    assert row_id is not None
    _audit_lifecycle(
        session,
        action="ai.price_version.replaced",
        target=row_id,
        now=now,
        reason=cleaned,
        predecessor=predecessor,
        successor=successor,
    )
    return {
        "state": "replaced",
        "price_version_id": str(row_id),
        "predecessor_id": str(predecessor_id),
    }


async def reverify_price(
    session: TransactionSession,
    *,
    predecessor_id: uuid.UUID,
    successor: PriceVersion,
    now: dt.datetime,
    reason: str,
) -> dict[str, str]:
    """Record a fresh verification of the same rates. Any rate difference is refused."""
    cleaned = _check_action_inputs(now, reason)
    if successor.effective_from < now:
        raise PriceVersionInvalidError("reverification_cannot_start_in_past")
    if successor.verified_on > now.astimezone(IST).date():
        raise PriceVersionInvalidError("verified_on_in_future")
    predecessor = await _predecessor(session, predecessor_id)
    if (predecessor.provider, predecessor.model, predecessor.feature) != (
        successor.provider,
        successor.model,
        successor.feature,
    ):
        raise PriceVersionInvalidError("successor_must_match_predecessor_key")
    if successor.verified_on <= predecessor.verified_on:
        raise PriceVersionInvalidError("reverification_must_be_newer")
    if _rate_identity(predecessor) != _rate_identity(successor):
        raise PriceConflictError("reverification_rates_differ_use_replace")
    row_id = await _close_and_insert(
        session,
        predecessor_id=predecessor_id,
        successor=successor,
        at=successor.effective_from,
        reason=cleaned,
    )
    assert row_id is not None
    _audit_lifecycle(
        session,
        action="ai.price_version.reverified",
        target=row_id,
        now=now,
        reason=cleaned,
        predecessor=predecessor,
        successor=successor,
    )
    return {
        "state": "reverified",
        "price_version_id": str(row_id),
        "predecessor_id": str(predecessor_id),
    }


async def suspend_price(
    session: TransactionSession,
    *,
    predecessor_id: uuid.UUID,
    now: dt.datetime,
    reason: str,
) -> dict[str, str]:
    """Stop new admissions at ``now``. Existing obligations and reconciliation are unaffected."""
    cleaned = _check_action_inputs(now, reason)
    predecessor = await _predecessor(session, predecessor_id)
    await _close_and_insert(
        session,
        predecessor_id=predecessor_id,
        successor=None,
        at=now,
        reason=cleaned,
    )
    audit(
        session,
        actor=None,
        action="ai.price_version.suspended",
        entity="ai_price_version",
        target=predecessor_id,
        now=now,
        reason=cleaned,
        after={
            "provider": predecessor.provider,
            "model": predecessor.model,
            "feature": predecessor.feature,
            "effective_until": now.isoformat(),
        },
    )
    return {"state": "suspended", "price_version_id": str(predecessor_id)}


def _audit_lifecycle(
    session: TransactionSession,
    *,
    action: str,
    target: uuid.UUID,
    now: dt.datetime,
    reason: str,
    predecessor: PriceVersion,
    successor: PriceVersion,
) -> None:
    audit(
        session,
        actor=None,
        action=action,
        entity="ai_price_version",
        target=target,
        now=now,
        reason=reason,
        after={
            "predecessor_id": predecessor.version_id,
            "provider": successor.provider,
            "model": successor.model,
            "feature": successor.feature.value,
            "effective_from": successor.effective_from.isoformat(),
            "closed_predecessor_at": successor.effective_from.isoformat(),
            "verified_on": successor.verified_on.isoformat(),
            "source_url": successor.source_url,
            "rate_micro_inr": successor.rate_micro_inr,
            "rates_changed": _fields(predecessor) != _fields(successor),
        },
    )


__all__ = [
    "CATALOGUES",
    "catalogue_versions",
    "provision_catalogue",
    "replace_price",
    "reverify_price",
    "suspend_price",
]
