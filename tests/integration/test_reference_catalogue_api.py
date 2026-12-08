"""Trades and employer categories through the public API, against real PostgreSQL (D5/D6).

Acceptance covered: inactive rows are excluded; ``sort_order`` is respected; ties
are broken by ``name_en`` and then ``id``; and the English fallback is applied with
``is_fallback`` set only when a requested translation is missing.

Expected orders are computed by SQL in the test, so no assertion depends on a
random UUID literal.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import Settings
from app.main import create_app
from app.modules.reference.seed import run_seed
from sqlalchemy import text

from tests.support import lifespan_client

pytestmark = pytest.mark.integration


@pytest.fixture
async def client(integration_settings: Settings) -> Any:
    app = create_app(integration_settings)
    async with lifespan_client(app) as http:
        yield http


@pytest.fixture
async def seeded(sessionmaker: Any, truncate_tables: None) -> Any:
    await run_seed(sessionmaker, apply=True)
    return sessionmaker


async def _execute(sessionmaker: Any, sql: str, params: dict[str, Any] | None = None) -> None:
    async with sessionmaker() as session, session.begin():
        await session.execute(text(sql), params or {})


async def _expected_order(sessionmaker: Any, table: str) -> list[str]:
    """Active slugs in the contract order ``(sort_order, name_en, id)``, computed by SQL."""
    assert table in {"trades", "employer_categories"}
    async with sessionmaker() as session:
        rows = (
            await session.execute(
                text(
                    f"SELECT slug FROM {table} WHERE is_active "  # noqa: S608
                    "ORDER BY sort_order, name_en, id"
                )
            )
        ).all()
    return [str(row[0]) for row in rows]


async def test_inactive_trades_are_excluded_from_the_public_list(client: Any, seeded: Any) -> None:
    await _execute(seeded, "UPDATE trades SET is_active = false WHERE slug = 'mason'")
    response = await client.get("/api/v1/ref/trades")
    slugs = [item["slug"] for item in response.json()["items"]]
    assert "mason" not in slugs
    assert len(slugs) == 14
    assert slugs == await _expected_order(seeded, "trades")


async def test_trades_follow_sort_order_then_name_then_id(client: Any, seeded: Any) -> None:
    """A lower sort_order moves a trade first; equal keys fall back to name, then id."""
    await _execute(seeded, "UPDATE trades SET sort_order = -10 WHERE slug = 'electrician'")
    await _execute(
        seeded,
        "UPDATE trades SET sort_order = 99, name_en = 'Tie Trade' "
        "WHERE slug IN ('mason', 'plumber')",
    )
    response = await client.get("/api/v1/ref/trades")
    slugs = [item["slug"] for item in response.json()["items"]]
    assert slugs[0] == "electrician"
    assert slugs == await _expected_order(seeded, "trades")
    tied_in_response = [slug for slug in slugs if slug in {"mason", "plumber"}]
    async with seeded() as session:
        tied_by_id = [
            str(row[0])
            for row in (
                await session.execute(
                    text("SELECT slug FROM trades WHERE slug IN ('mason', 'plumber') ORDER BY id")
                )
            ).all()
        ]
    assert len(tied_in_response) == 2
    assert tied_in_response == tied_by_id, "equal sort_order and name fall back to id"


async def test_employer_categories_follow_the_same_contract(client: Any, seeded: Any) -> None:
    await _execute(
        seeded,
        "UPDATE employer_categories SET is_active = false WHERE slug = "
        "(SELECT slug FROM employer_categories ORDER BY slug LIMIT 1)",
    )
    await _execute(
        seeded,
        "UPDATE employer_categories SET sort_order = 1 WHERE slug = "
        "(SELECT slug FROM employer_categories WHERE is_active ORDER BY slug DESC LIMIT 1)",
    )
    response = await client.get("/api/v1/ref/employer-categories")
    slugs = [item["slug"] for item in response.json()["items"]]
    assert len(slugs) == 9
    assert slugs == await _expected_order(seeded, "employer_categories")


async def test_hindi_fallback_is_applied_only_where_a_translation_is_missing(
    client: Any, seeded: Any
) -> None:
    """Mason has a Hindi name; Odia is never supplied, so Odia always falls back."""
    hindi = await client.get("/api/v1/ref/trades", headers={"Accept-Language": "hi"})
    by_slug = {item["slug"]: item for item in hindi.json()["items"]}
    assert by_slug["mason"]["display_name"] == by_slug["mason"]["name_hi"]
    assert by_slug["mason"]["is_fallback"] is False
    assert by_slug["mason"]["review"]["hi"] == "unreviewed"

    await _execute(
        seeded, "UPDATE trades SET name_hi = NULL, name_hi_review = 'missing' WHERE slug = 'mason'"
    )
    missing = await client.get("/api/v1/ref/trades", headers={"Accept-Language": "hi"})
    mason = next(i for i in missing.json()["items"] if i["slug"] == "mason")
    assert mason["display_name"] == mason["name_en"]
    assert mason["is_fallback"] is True

    odia = await client.get("/api/v1/ref/trades", headers={"Accept-Language": "or"})
    assert all(item["is_fallback"] is True for item in odia.json()["items"])
    assert all(item["display_name"] == item["name_en"] for item in odia.json()["items"])

    english = await client.get("/api/v1/ref/trades", headers={"Accept-Language": "en"})
    assert all(item["is_fallback"] is False for item in english.json()["items"])
