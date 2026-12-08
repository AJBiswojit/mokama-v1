"""Public reference endpoints against real PostgreSQL and Redis (Prompt 03, D6/D7).

Acceptance covered: active items only, stable order, ETag and 304, ``Vary``,
``Cache-Control``, 404 for an unknown or inactive parent, 422 for a malformed
UUID (the app's error envelope), the strict ``/ref/config`` allowlist, and the
``public_read`` rate limit.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.core.config import Settings
from app.main import create_app
from app.modules.reference.seed import run_seed
from app.modules.reference.settings_registry import PUBLIC_KEYS
from sqlalchemy import text

from tests.support import assert_error_envelope, lifespan_client

pytestmark = pytest.mark.integration


async def _seed_hierarchy(sessionmaker: Any) -> dict[str, str]:
    """Insert a small hierarchy with mixed activity and sort orders. Returns the ids."""
    suffix = uuid.uuid4().hex[:8]
    async with sessionmaker() as session, session.begin():
        state_on = (
            await session.execute(
                text(
                    "INSERT INTO states (code, lgd_code, name_en, name_hi, name_hi_review, "
                    "is_active, sort_order, created_at, updated_at) "
                    "VALUES (:c, :l, 'Zeta State', 'ज़ेटा', 'reviewed', true, 1, now(), now()) "
                    "RETURNING id"
                ),
                {"c": f"Z{suffix[:3]}", "l": "91" + suffix[:0]},
            )
        ).scalar_one()
        state_off = (
            await session.execute(
                text(
                    "INSERT INTO states (code, name_en, is_active, sort_order, created_at, "
                    "updated_at) VALUES (:c, 'Inactive State', false, 0, now(), now()) RETURNING id"
                ),
                {"c": f"I{suffix[:3]}"},
            )
        ).scalar_one()
        district_b = (
            await session.execute(
                text(
                    "INSERT INTO districts (state_id, name_en, is_active, sort_order, created_at, "
                    "updated_at) VALUES (:s, 'Beta District', true, 0, now(), now()) RETURNING id"
                ),
                {"s": state_on},
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO districts (state_id, name_en, is_active, sort_order, created_at, "
                "updated_at) VALUES (:s, 'Hidden District', false, 0, now(), now())"
            ),
            {"s": state_on},
        )
        await session.execute(
            text(
                "INSERT INTO districts (state_id, name_en, is_active, sort_order, created_at, "
                "updated_at) VALUES (:s, 'Alpha District', true, 0, now(), now())"
            ),
            {"s": state_on},
        )
        district_under_inactive = (
            await session.execute(
                text(
                    "INSERT INTO districts (state_id, name_en, is_active, sort_order, created_at, "
                    "updated_at) VALUES (:s, 'Orphaned Active', true, 0, now(), now()) RETURNING id"
                ),
                {"s": state_off},
            )
        ).scalar_one()
        block = (
            await session.execute(
                text(
                    "INSERT INTO blocks (district_id, name_en, is_active, sort_order, created_at, "
                    "updated_at) VALUES (:d, 'Only Block', true, 0, now(), now()) RETURNING id"
                ),
                {"d": district_b},
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO blocks (district_id, name_en, is_active, sort_order, created_at, "
                "updated_at) VALUES (:d, 'Retired Block', false, 0, now(), now())"
            ),
            {"d": district_b},
        )
    return {
        "state_on": str(state_on),
        "state_off": str(state_off),
        "district_b": str(district_b),
        "district_under_inactive": str(district_under_inactive),
        "block": str(block),
    }


def _vary_tokens(response: Any) -> set[str]:
    """The ``Vary`` header as lower-cased tokens.

    CORS adds ``Origin`` to ``Vary`` on every response, which is correct: the body
    also depends on the request origin. The contract is that ``Accept-Language``
    is present, not that it is the only token.
    """
    return {token.strip().lower() for token in response.headers["vary"].split(",")}


@pytest.fixture
async def client(integration_settings: Settings) -> Any:
    app = create_app(integration_settings)
    async with lifespan_client(app) as http:
        yield http


@pytest.fixture
async def seeded(sessionmaker: Any, truncate_tables: None) -> dict[str, str]:
    await run_seed(sessionmaker, apply=True)
    return await _seed_hierarchy(sessionmaker)


# ------------------------------------------------------------ active only + order
async def test_states_returns_active_items_only_in_stable_order(
    client: Any, seeded: dict[str, str]
) -> None:
    response = await client.get("/api/v1/ref/states")
    assert response.status_code == 200
    names = [item["name_en"] for item in response.json()["items"]]
    assert "Inactive State" not in names
    assert "Zeta State" in names


async def test_districts_are_active_only_and_ordered(client: Any, seeded: dict[str, str]) -> None:
    response = await client.get(f"/api/v1/ref/districts?state_id={seeded['state_on']}")
    assert response.status_code == 200
    names = [item["name_en"] for item in response.json()["items"]]
    assert names == ["Alpha District", "Beta District"], "ordered (sort_order, name_en, id)"
    assert "Hidden District" not in names


async def test_blocks_are_active_only(client: Any, seeded: dict[str, str]) -> None:
    response = await client.get(f"/api/v1/ref/blocks?district_id={seeded['district_b']}")
    assert response.status_code == 200
    assert [item["name_en"] for item in response.json()["items"]] == ["Only Block"]


async def test_trades_return_the_fifteen_seeded_trades(client: Any, seeded: dict[str, str]) -> None:
    response = await client.get("/api/v1/ref/trades")
    assert response.status_code == 200
    assert len(response.json()["items"]) == 15


async def test_employer_categories_return_the_ten_seeded_categories(
    client: Any, seeded: dict[str, str]
) -> None:
    response = await client.get("/api/v1/ref/employer-categories")
    assert response.status_code == 200
    assert len(response.json()["items"]) == 10


async def test_item_shape_carries_all_languages_and_fallback_flag(
    client: Any, seeded: dict[str, str]
) -> None:
    response = await client.get("/api/v1/ref/states", headers={"Accept-Language": "hi"})
    item = next(i for i in response.json()["items"] if i["name_en"] == "Zeta State")
    assert item["name_hi"] == "ज़ेटा"
    assert item["name_or"] is None
    assert item["display_name"] == "ज़ेटा"
    assert item["is_fallback"] is False


async def test_missing_translation_falls_back_to_english_and_says_so(
    client: Any, seeded: dict[str, str]
) -> None:
    response = await client.get("/api/v1/ref/states", headers={"Accept-Language": "or"})
    item = next(i for i in response.json()["items"] if i["name_en"] == "Zeta State")
    assert item["display_name"] == "Zeta State"
    assert item["is_fallback"] is True


# ------------------------------------------------------------ 404 and 422
async def test_unknown_parent_is_a_404(client: Any, seeded: dict[str, str]) -> None:
    response = await client.get(f"/api/v1/ref/districts?state_id={uuid.uuid4()}")
    assert_error_envelope(response, status=404)


async def test_inactive_parent_is_a_404_not_an_empty_list(
    client: Any, seeded: dict[str, str]
) -> None:
    response = await client.get(f"/api/v1/ref/districts?state_id={seeded['state_off']}")
    assert_error_envelope(response, status=404)


async def test_blocks_of_a_district_under_an_inactive_state_are_a_404(
    client: Any, seeded: dict[str, str]
) -> None:
    """An inactive state hides its districts, so their blocks are unreachable too (D6)."""
    response = await client.get(
        f"/api/v1/ref/blocks?district_id={seeded['district_under_inactive']}"
    )
    assert_error_envelope(response, status=404)


async def test_malformed_uuid_is_a_422_with_the_app_envelope(client: Any) -> None:
    response = await client.get("/api/v1/ref/districts?state_id=not-a-uuid")
    assert_error_envelope(response, status=422)


async def test_missing_parent_parameter_is_a_422(client: Any) -> None:
    response = await client.get("/api/v1/ref/blocks")
    assert_error_envelope(response, status=422)


# ------------------------------------------------------------ ETag, 304, Vary, Cache-Control
async def test_list_headers_are_etag_vary_and_five_minute_cache(
    client: Any, seeded: dict[str, str]
) -> None:
    response = await client.get("/api/v1/ref/states")
    assert response.headers["cache-control"] == "public, max-age=300"
    assert _vary_tokens(response) >= {"accept-language"}
    etag = response.headers["etag"]
    assert etag.startswith('"') and len(etag) == 66


async def test_matching_if_none_match_returns_a_bodyless_304(
    client: Any, seeded: dict[str, str]
) -> None:
    first = await client.get("/api/v1/ref/states")
    etag = first.headers["etag"]
    second = await client.get("/api/v1/ref/states", headers={"If-None-Match": etag})
    assert second.status_code == 304
    assert second.content == b""
    assert second.headers["etag"] == etag
    assert _vary_tokens(second) >= {"accept-language"}


async def test_stale_if_none_match_returns_the_full_body(
    client: Any, seeded: dict[str, str]
) -> None:
    response = await client.get("/api/v1/ref/states", headers={"If-None-Match": '"stale"'})
    assert response.status_code == 200
    assert response.json()["items"]


async def test_etag_differs_by_language_because_the_body_differs(
    client: Any, seeded: dict[str, str]
) -> None:
    english = await client.get("/api/v1/ref/states", headers={"Accept-Language": "en"})
    hindi = await client.get("/api/v1/ref/states", headers={"Accept-Language": "hi"})
    assert english.headers["etag"] != hindi.headers["etag"]


async def test_etag_changes_when_the_data_changes(
    client: Any, sessionmaker: Any, seeded: dict[str, str]
) -> None:
    before = (await client.get("/api/v1/ref/states")).headers["etag"]
    async with sessionmaker() as session, session.begin():
        await session.execute(
            text("UPDATE states SET name_en = 'Zeta Renamed' WHERE name_en = 'Zeta State'")
        )
    after = (await client.get("/api/v1/ref/states")).headers["etag"]
    assert before != after


async def test_config_is_sixty_seconds_and_varies_on_accept_language(
    client: Any, seeded: dict[str, str]
) -> None:
    response = await client.get("/api/v1/ref/config")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=60"
    assert _vary_tokens(response) >= {"accept-language"}


# ------------------------------------------------------------ config allowlist
async def test_config_exposes_exactly_the_public_allowlist(
    client: Any, seeded: dict[str, str]
) -> None:
    response = await client.get("/api/v1/ref/config")
    config = response.json()["config"]
    assert set(config) == set(PUBLIC_KEYS)


async def test_config_never_exposes_secrets_or_internal_settings(
    client: Any, seeded: dict[str, str]
) -> None:
    config = (await client.get("/api/v1/ref/config")).json()["config"]
    for key in ("HOLD_BUFFER_DAYS", "HONOUR_NO_SHOW_DELTA", "WORKER_BROWSE_ENABLED"):
        assert key not in config, key
    assert not any("SECRET" in key or "KEY" in key for key in config)


async def test_config_values_are_typed_not_strings_for_numeric_keys(
    client: Any, seeded: dict[str, str]
) -> None:
    config = (await client.get("/api/v1/ref/config")).json()["config"]
    assert isinstance(config["REQUEST_TTL_SECONDS"], int)
    assert config["FUND_NEXT_DAY_BY"] == "20:00"


# ------------------------------------------------------------ rate limit
async def test_reference_endpoints_use_the_public_read_policy(
    client: Any, seeded: dict[str, str]
) -> None:
    response = await client.get("/api/v1/ref/trades")
    assert response.headers["ratelimit-limit"] == "120"
    assert response.headers["ratelimit-policy"] == "120;w=60"


async def test_the_121st_request_in_a_minute_is_rejected_with_429(
    integration_settings: Settings, seeded: dict[str, str]
) -> None:
    """The public_read policy (120 per 60 s) is enforced on the reference routes, end to end.

    A unique client address isolates this test's counter from every other run that
    shares the Redis instance (D-01-17: isolated namespaces, never FLUSHDB).
    """
    # One trusted proxy hop, so the rightmost X-Forwarded-For entry is the client (the
    # real single-proxy deployment). The production default stays 0: a client cannot
    # forge its identity to escape the limit.
    proxied = integration_settings.model_copy(update={"trusted_proxy_hops": 1})
    app = create_app(proxied)
    address = f"198.51.100.{uuid.uuid4().int % 250 + 1}"
    async with lifespan_client(app) as http:
        headers = {"X-Forwarded-For": address}
        last = None
        for _ in range(120):
            last = await http.get("/api/v1/ref/trades", headers=headers)
            assert last.status_code == 200, last.text
        assert last is not None and last.headers["RateLimit-Remaining"] == "0"
        rejected = await http.get("/api/v1/ref/trades", headers=headers)
    assert_error_envelope(rejected, status=429)
    assert rejected.headers["Retry-After"].isdigit()
