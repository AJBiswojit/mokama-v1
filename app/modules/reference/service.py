"""Reference read use cases: shape, localisation and the canonical body (D6).

The service returns plain dictionaries. The router turns them into a response
with ETag, Cache-Control and Vary. The ETag is the SHA-256 of the canonical
JSON of exactly this body, so a change of language, data or order changes it.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from app.core.errors import NotFound
from app.core.uow import TransactionSession
from app.db.models.reference import Block, District, EmployerCategory, State, Trade
from app.modules.reference import repository
from app.modules.reference.settings_service import SettingsService

#: Public list responses may be cached for this long (D6).
LIST_MAX_AGE_SECONDS: Final[int] = 300
#: The public configuration changes more often, so it is cached for less time (D6).
CONFIG_MAX_AGE_SECONDS: Final[int] = 60


def localise(
    name_en: str, name_hi: str | None, name_or: str | None, language: str
) -> tuple[str, bool]:
    """Return ``(display_name, is_fallback)``.

    ``is_fallback`` is true only when a non-English language was requested and
    that translation is missing, so English was shown instead.
    """
    if language == "hi" and name_hi:
        return name_hi, False
    if language == "or" and name_or:
        return name_or, False
    return name_en, language != "en"


def _names(row: Any, language: str) -> dict[str, Any]:
    display, fallback = localise(row.name_en, row.name_hi, row.name_or, language)
    return {
        "id": str(row.id),
        "name_en": row.name_en,
        "name_hi": row.name_hi,
        "name_or": row.name_or,
        "display_name": display,
        "is_fallback": fallback,
        "review": {"hi": row.name_hi_review, "or": row.name_or_review},
    }


def _state(row: State, language: str) -> dict[str, Any]:
    return {**_names(row, language), "code": row.code, "lgd_code": row.lgd_code}


def _district(row: District, language: str) -> dict[str, Any]:
    return {
        **_names(row, language),
        "state_id": str(row.state_id),
        "lgd_code": row.lgd_code,
    }


def _block(row: Block, language: str) -> dict[str, Any]:
    return {
        **_names(row, language),
        "district_id": str(row.district_id),
        "lgd_code": row.lgd_code,
    }


def _trade(row: Trade, language: str) -> dict[str, Any]:
    return {**_names(row, language), "slug": row.slug}


def _category(row: EmployerCategory, language: str) -> dict[str, Any]:
    return {**_names(row, language), "slug": row.slug}


async def list_states(session: TransactionSession, language: str) -> dict[str, Any]:
    rows = await repository.active_states(session)
    return {"items": [_state(row, language) for row in rows]}


async def list_districts(
    session: TransactionSession, state_id: uuid.UUID, language: str
) -> dict[str, Any]:
    if await repository.active_state(session, state_id) is None:
        raise NotFound(details={"parent": "state"})
    rows = await repository.active_districts(session, state_id)
    return {"items": [_district(row, language) for row in rows]}


async def list_blocks(
    session: TransactionSession, district_id: uuid.UUID, language: str
) -> dict[str, Any]:
    if await repository.active_district(session, district_id) is None:
        raise NotFound(details={"parent": "district"})
    rows = await repository.active_blocks(session, district_id)
    return {"items": [_block(row, language) for row in rows]}


async def list_trades(session: TransactionSession, language: str) -> dict[str, Any]:
    rows = await repository.active_trades(session)
    return {"items": [_trade(row, language) for row in rows]}


async def list_employer_categories(session: TransactionSession, language: str) -> dict[str, Any]:
    rows = await repository.active_employer_categories(session)
    return {"items": [_category(row, language) for row in rows]}


async def public_config(settings: SettingsService) -> dict[str, Any]:
    """Only the keys flagged ``public`` in the registry (strict allowlist)."""
    return {"config": await settings.public_config()}


__all__ = [
    "CONFIG_MAX_AGE_SECONDS",
    "LIST_MAX_AGE_SECONDS",
    "list_blocks",
    "list_districts",
    "list_employer_categories",
    "list_states",
    "list_trades",
    "localise",
    "public_config",
]
