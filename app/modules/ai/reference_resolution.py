"""Authoritative trade and geography resolution for voice/text job drafts (Batch 19C-3).

Only the backend establishes reference identities. The provider supplies labels, never IDs.
Every returned identity is a row from the existing reference catalogue, and every returned label
is the catalogue's own ``name_en``. Provider text is never echoed back as a label, so free text
cannot travel into a reference suggestion.

Rules:
- Matching is exact after Unicode NFC and case folding of the catalogue names (English, Hindi,
  Odia) and, for trades, the slug. No fuzzy guessing and no approved-alias table exists yet, so
  aliases are not matched (tracked blocker).
- Only active catalogue rows are selectable. A label that matches only inactive rows is
  ``inactive`` (geography: ``unsupported_geography``). The pilot area is never widened.
- The hierarchy is enforced: a district must belong to the resolved state, and a block to the
  resolved district. A conflict is reported as ``contradictory``; nothing is repaired.
- A precise address is never derived from a city, district or block. ``address_text`` is always
  reported as missing.
- Results are suggestions for employer review. Nothing here creates a job or an ID in a job.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Iterable, Sequence
from enum import StrEnum
from typing import Any, Final

from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.uow import TransactionSession
from app.db.models.reference import REVIEW_REVIEWED, Block, District, State, Trade
from app.modules.ai.voice_draft import LocationText

MAX_CANDIDATES: Final = 5
_WS_RE: Final = re.compile(r"\s+")


class RefStatus(StrEnum):
    EXACT = "exact"
    IMPLIED = "implied"
    AMBIGUOUS = "ambiguous"
    MISSING = "missing"
    UNKNOWN = "unknown"
    INACTIVE = "inactive"
    UNSUPPORTED_GEOGRAPHY = "unsupported_geography"
    CONTRADICTORY = "contradictory"


class Candidate(BaseModel):
    model_config = {"frozen": True}

    id: uuid.UUID
    label: str


class RefResolution(BaseModel):
    """One reference suggestion. ``id`` is set only for ``exact`` and ``implied``."""

    status: RefStatus
    id: uuid.UUID | None = None
    label: str | None = None
    candidates: list[Candidate] = Field(default_factory=list, max_length=MAX_CANDIDATES)


class ReferenceResolution(BaseModel):
    trade: RefResolution
    state: RefResolution
    district: RefResolution
    block: RefResolution
    #: Always present: a precise worksite address is entered by the employer, never derived.
    address_text_missing: bool = True
    conflicts: list[str] = Field(default_factory=list)


def normalise(value: str | None) -> str | None:
    if value is None:
        return None
    text = unicodedata.normalize("NFC", value).casefold()
    text = _WS_RE.sub(" ", text).strip(" .,;:-")
    return text or None


def _names(row: Any, *, with_slug: bool = False) -> set[str]:
    """Names that may establish a match.

    English names and slugs always count. A Hindi or Odia name counts only once it is marked
    ``reviewed``. An unreviewed translation must never decide an authoritative match.
    """
    values: list[str | None] = [row.name_en]
    if row.name_hi_review == REVIEW_REVIEWED:
        values.append(row.name_hi)
    if row.name_or_review == REVIEW_REVIEWED:
        values.append(row.name_or)
    if with_slug:
        values.append(getattr(row, "slug", None))
    return {n for n in (normalise(v) for v in values if v) if n}


def _matches(label: str | None, row: Any, *, with_slug: bool = False) -> bool:
    return label is not None and label in _names(row, with_slug=with_slug)


def _classify(
    label: str | None,
    active: Sequence[Any],
    inactive: Sequence[Any],
    *,
    geography: bool,
    with_slug: bool = False,
) -> RefResolution:
    if label is None:
        return RefResolution(status=RefStatus.MISSING)
    hits = [r for r in active if _matches(label, r, with_slug=with_slug)]
    if len(hits) == 1:
        return RefResolution(status=RefStatus.EXACT, id=hits[0].id, label=hits[0].name_en)
    if len(hits) > 1:
        return RefResolution(status=RefStatus.AMBIGUOUS, candidates=_candidates(hits))
    if any(_matches(label, r, with_slug=with_slug) for r in inactive):
        status = RefStatus.UNSUPPORTED_GEOGRAPHY if geography else RefStatus.INACTIVE
        return RefResolution(status=status)
    return RefResolution(status=RefStatus.UNKNOWN)


def _candidates(rows: Iterable[Any]) -> list[Candidate]:
    return [Candidate(id=r.id, label=r.name_en) for r in list(rows)[:MAX_CANDIDATES]]


async def resolve_references(
    session: TransactionSession,
    *,
    trade_text: str | None,
    location: LocationText | None,
) -> ReferenceResolution:
    """Read-only resolution against the active catalogue. Call in a read transaction."""
    trades = list((await session.execute(select(Trade))).scalars())
    states = list((await session.execute(select(State))).scalars())
    districts = list((await session.execute(select(District))).scalars())
    blocks = list((await session.execute(select(Block))).scalars())

    conflicts: list[str] = []
    trade = _classify(
        normalise(trade_text),
        [t for t in trades if t.is_active],
        [t for t in trades if not t.is_active],
        geography=False,
        with_slug=True,
    )

    loc = location or LocationText()
    state_label = normalise(loc.state)
    district_label = normalise(loc.district)
    block_label = normalise(loc.block)

    active_states = [s for s in states if s.is_active]
    inactive_states = [s for s in states if not s.is_active]
    state = _classify(state_label, active_states, inactive_states, geography=True)

    active_districts = [d for d in districts if d.is_active]
    state_id = state.id if state.status is RefStatus.EXACT else None
    district = _resolve_child(
        district_label,
        active_districts,
        [d for d in districts if not d.is_active],
        parent_id=state_id,
        parent_attr="state_id",
        conflicts=conflicts,
        label_name="district",
    )
    if district.status is RefStatus.EXACT and state.status is RefStatus.MISSING:
        district_row = next(d for d in districts if d.id == district.id)
        parent = next(s for s in states if s.id == district_row.state_id)
        state = RefResolution(status=RefStatus.IMPLIED, id=parent.id, label=parent.name_en)
    if state.status is RefStatus.EXACT and district.status is RefStatus.EXACT:
        district_row = next(d for d in districts if d.id == district.id)
        if district_row.state_id != state.id:
            conflicts.append("district_not_in_state")
            district = RefResolution(status=RefStatus.CONTRADICTORY)

    active_block_pool = [b for b in blocks if b.is_active]
    block_district_id = district.id if district.status is RefStatus.EXACT else None
    block = _resolve_child(
        block_label,
        active_block_pool,
        [b for b in blocks if not b.is_active],
        parent_id=block_district_id,
        parent_attr="district_id",
        conflicts=conflicts,
        label_name="block",
    )
    if block.status is RefStatus.EXACT and district.status is RefStatus.MISSING:
        block_row = next(b for b in blocks if b.id == block.id)
        parent = next(d for d in districts if d.id == block_row.district_id)
        district = RefResolution(status=RefStatus.IMPLIED, id=parent.id, label=parent.name_en)
        if state.status is RefStatus.MISSING:
            grand = next(s for s in states if s.id == parent.state_id)
            state = RefResolution(status=RefStatus.IMPLIED, id=grand.id, label=grand.name_en)
    if block.status is RefStatus.EXACT and district.status in (RefStatus.EXACT, RefStatus.IMPLIED):
        block_row = next(b for b in blocks if b.id == block.id)
        if block_row.district_id != district.id:
            conflicts.append("block_not_in_district")
            block = RefResolution(status=RefStatus.CONTRADICTORY)

    return ReferenceResolution(
        trade=trade, state=state, district=district, block=block, conflicts=conflicts
    )


def _resolve_child(
    label: str | None,
    active: Sequence[Any],
    inactive: Sequence[Any],
    *,
    parent_id: uuid.UUID | None,
    parent_attr: str,
    conflicts: list[str],
    label_name: str,
) -> RefResolution:
    """Resolve a district or block, preferring the already-resolved parent scope.

    Without a resolved parent the whole catalogue is searched. A match only outside the resolved
    parent is a contradiction, never a silent override.
    """
    if label is None:
        return RefResolution(status=RefStatus.MISSING)
    if parent_id is None:
        return _classify(label, active, inactive, geography=True)
    scoped = [r for r in active if getattr(r, parent_attr) == parent_id]
    scoped_inactive = [r for r in inactive if getattr(r, parent_attr) == parent_id]
    result = _classify(label, scoped, scoped_inactive, geography=True)
    if result.status is not RefStatus.UNKNOWN:
        return result
    elsewhere = _classify(label, active, inactive, geography=True)
    if elsewhere.status in (RefStatus.EXACT, RefStatus.AMBIGUOUS):
        conflicts.append(f"{label_name}_outside_parent")
        return RefResolution(status=RefStatus.CONTRADICTORY)
    return result


__all__ = [
    "Candidate",
    "RefResolution",
    "RefStatus",
    "ReferenceResolution",
    "normalise",
    "resolve_references",
]
