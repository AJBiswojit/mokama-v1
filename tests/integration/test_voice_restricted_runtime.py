"""Batch 19C-3: the complete WF-15 voice journey as the restricted ``mokama_app`` runtime role.

The ASGI application is started with a database URL that authenticates as ``mokama_app``. The
owner connection only seeds fixtures and sets a throwaway password for the runtime role. Every
request in the journey (session and role checks, consent, reference resolution, STT and LLM
accounting, price admission, validation and ordinary job creation) therefore runs with the
production runtime privileges. Privilege facts are read from PostgreSQL itself.
"""

# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from tests.integration.ai_consent_support import quota_redis  # noqa: F401
from tests.integration.jobs_support import client_for, reference_data
from tests.integration.test_honour_merge_gate import _runtime_engine
from tests.integration.voice_e2e_support import (
    NOW,
    PATH_JOBS,
    PATH_PARSE,
    PATH_STT,
    FixedClock,
    Wire,
    auth_headers,
    business_counts,
    job_from_draft,
    llm_response,
    make_app,
    new_employer,
    prepare_catalogue,
    settings_for,
    stt_response,
)
from tests.unit.speech_fixtures import wav_bytes

pytestmark = pytest.mark.integration

TRANSCRIPT = "I need two masons in Khordha for tiling work from the fourth, nine to five"
EXTRACTION = {
    "title": "Mason for tiling work",
    "trade_text": "Masonry",
    "job_type": "per_day",
    "start_date": "2027-01-04",
    "end_date": "2027-01-04",
    "start_time": "09:00",
    "end_time": "17:00",
    "workers_needed": 1,
    "wage_scope": None,
    "wage_per_day_rupees": 800,
    "rate_per_hour_rupees": None,
    "max_hours": None,
    "location_text": {
        "state": "Odisha",
        "district": "Khordha",
        "block": "Balianta",
        "locality": None,
    },
    "description": "Tiling work at the site, eight hour shift",
    "language_detected": "en",
    "missing_fields": [],
    "uncertain_fields": [],
    "confidence": 0.9,
}


async def test_wf15_journey_executes_end_to_end_as_mokama_app_with_no_table_wide_privilege(
    test_settings: Any,
    sessionmaker: Any,
    truncate_tables: None,
    quota_redis: Any,
    test_database_url: str,
) -> None:
    await quota_redis.delete("ai:circuit:sarvam:stt", "ai:circuit:sarvam:job_parse")
    owner_engine, runtime_engine, password = await _runtime_engine(test_database_url)
    runtime_url = make_url(test_database_url).set(username="mokama_app", password=password)
    try:
        # Owner-side seeding only: reference data, price versions (synthetic successor), consent.
        refs = await reference_data(sessionmaker)
        await prepare_catalogue(sessionmaker, successor_llm=True)
        who = await new_employer(sessionmaker, refs)

        # Identity and privilege facts, read from the restricted connection.
        async with runtime_engine.connect() as connection:
            identity = (await connection.execute(text("SELECT current_user, session_user"))).one()
            privileges = (
                await connection.execute(
                    text(
                        "SELECT has_table_privilege('mokama_app','jobs','TRUNCATE'), "
                        "has_table_privilege('mokama_app','jobs','REFERENCES'), "
                        "has_table_privilege('mokama_app','ai_price_versions','INSERT'), "
                        "has_table_privilege('mokama_app','ai_attempts','TRUNCATE'), "
                        "has_table_privilege('mokama_app','ai_reservations','TRUNCATE')"
                    )
                )
            ).one()
        assert identity[0] == "mokama_app" and identity[1] == "mokama_app"
        # Ordinary job creation needs insert on jobs; the runtime never truncates or rewrites
        # the ledger, and cannot seed price versions.
        assert privileges[0] is False and privileges[1] is False
        assert privileges[2] is False and privileges[3] is False and privileges[4] is False

        settings = settings_for(test_settings)
        clock = FixedClock(NOW)
        stt = Wire(lambda _r: stt_response(TRANSCRIPT, "en-IN"))
        llm = Wire(lambda _r: llm_response(json.dumps(EXTRACTION)))
        app = make_app(
            settings,
            clock,
            stt=stt,
            llm=llm,
            database_url=runtime_url.render_as_string(hide_password=False),
        )
        async with app.router.lifespan_context(app), client_for(app) as client:
            assert app.state.engine.url.username == "mokama_app"  # the app's own engine
            transcribed = await client.post(
                PATH_STT,
                headers=auth_headers(settings, who, clock, "rt-stt"),
                files={"file": ("clip.wav", wav_bytes(16_000), "audio/wav")},
                data={"language": "en"},
            )
            assert transcribed.status_code == 200, transcribed.text
            parsed = await client.post(
                PATH_PARSE,
                headers=auth_headers(settings, who, clock, "rt-parse"),
                json={"text": transcribed.json()["transcript"], "source": "voice_transcript"},
            )
            assert parsed.status_code == 200, parsed.text
            body = parsed.json()
            assert body["status"] == "draft"
            job = job_from_draft(body["draft"], body["references"])
            created = await client.post(
                PATH_JOBS, headers=auth_headers(settings, who, clock, "rt-create"), json=job
            )
        assert created.status_code == 201, created.text
        assert stt.count == 1 and llm.count == 1
        assert stt.transaction_open_at_send == [False] and llm.transaction_open_at_send == [False]
        counts = await business_counts(sessionmaker)
        assert counts["jobs"] == 1 and counts["booking_assignments"] == 0
        assert counts["escrow_tranches"] == 0 and counts["payment_operations"] == 0

        # Existing denial boundaries, each refused in its own transaction by privilege.
        for statement in (
            "TRUNCATE ai_reservations",
            "TRUNCATE jobs",
            "DROP TABLE jobs",
            "CREATE TABLE voice_probe_rt (id int)",
            "INSERT INTO ai_price_versions (provider, model, feature, billing_unit, currency, "
            "effective_from, verified_on, source_url, rate_micro_inr) VALUES ('sarvam', 'x', "
            "'stt', 'per_minute', 'INR', now(), CURRENT_DATE, 'https://x.example', 1)",
            "UPDATE ai_price_versions SET rate_micro_inr = 1",
            "DELETE FROM ai_attempts",
        ):
            with pytest.raises(DBAPIError, match=r"permission denied|must be owner"):
                async with runtime_engine.begin() as connection:
                    await connection.execute(text(statement))
    finally:
        await runtime_engine.dispose()
        await owner_engine.dispose()
        await quota_redis.delete("ai:circuit:sarvam:stt", "ai:circuit:sarvam:job_parse")
