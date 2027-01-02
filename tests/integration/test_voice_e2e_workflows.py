"""Batch 19C-3 final evidence: sixteen voice-flow workflows through the real application.

Each workflow drives ``POST /api/v1/ai/stt``, ``POST /api/v1/ai/job-parse`` and, where the
workflow says so, ``POST /api/v1/jobs`` over ASGI, against real PostgreSQL and Redis. The only
mock is the outbound HTTP boundary. Numbering WF-01 to WF-16 matches the Batch 19C-3 matrix.
Assertions read persisted state or the recorded wire, not return values alone.

Every transcript, provider output and personal-looking value here is synthetic. Language
fixtures are contract fixtures, not speech-recognition or extraction accuracy evidence.
"""

# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid
from typing import Any

import httpx
import pytest
from app.core.uow import UnitOfWork
from app.db.models.identity import UserRoleAssignment
from app.db.models.jobs import Job
from app.modules.ai import consent, quota
from app.modules.ai.quota import JOB_PARSE_DAILY
from app.modules.jobs.schemas import JobCreate
from sqlalchemy import select, text

from tests.integration.ai_consent_support import quota_redis  # noqa: F401
from tests.integration.jobs_support import client_for, job_body, reference_data
from tests.integration.voice_e2e_support import (
    NOW,
    PATH_JOBS,
    PATH_PARSE,
    PATH_STT,
    FixedClock,
    Wire,
    add_geography_fixtures,
    ai_counts,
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

# Synthetic transcripts. Hindi and Odia strings are contract fixtures: not native-reviewed and not
# evidence of recognition accuracy. The Odia sample is the repository's existing synthetic sample
# with its location phrase removed.
EN_TRANSCRIPT = "I need two masons in Khordha for tiling work from the fourth, nine to five"
OR_TRANSCRIPT = "ମୋତେ ଦୁଇ ଜଣ ମିସ୍ତ୍ରୀ ଦରକାର"
HI_OBSOLETE = "मुझे दो मिस्त्री चाहिए, ₹600 प्रति दिन"
HI_CORRECTED = "मुझे दो मिस्त्री चाहिए, ₹800 प्रति दिन"

BASE_EXTRACTION: dict[str, Any] = {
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


def extraction(**overrides: Any) -> str:
    """Synthetic provider output: a JSON object in the I3 shape. Never an accuracy claim."""
    return json.dumps({**BASE_EXTRACTION, **overrides})


def sent(request: httpx.Request) -> str:
    """The outbound chat body with non-ASCII text restored, for substring assertions."""
    return json.dumps(json.loads(request.content), ensure_ascii=False)


async def stt_call(
    client: Any, settings: Any, who: Any, clock: Any, *, language: str, key: str
) -> Any:
    return await client.post(
        PATH_STT,
        headers=auth_headers(settings, who, clock, key),
        files={"file": ("clip.wav", wav_bytes(16_000), "audio/wav")},
        data={"language": language},
    )


async def parse_call(
    client: Any,
    settings: Any,
    who: Any,
    clock: Any,
    *,
    text_: str,
    key: str,
    source: str = "voice_transcript",
) -> Any:
    return await client.post(
        PATH_PARSE,
        headers=auth_headers(settings, who, clock, key),
        json={"text": text_, "source": source},
    )


async def create_call(
    client: Any, settings: Any, who: Any, clock: Any, body: dict[str, Any], key: str
) -> Any:
    return await client.post(PATH_JOBS, headers=auth_headers(settings, who, clock, key), json=body)


async def reservations(sessionmaker: Any) -> list[dict[str, Any]]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = await uow.session.execute(
            text(
                "SELECT feature, state, reserved_micro_inr, actual_micro_inr FROM ai_reservations "
                "ORDER BY created_at"
            )
        )
        return [dict(row._mapping) for row in rows]


async def attempts(sessionmaker: Any) -> list[str]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = await uow.session.execute(
            text("SELECT state FROM ai_attempts ORDER BY created_at, attempt_no")
        )
        return [row[0] for row in rows]


async def budget_totals(sessionmaker: Any) -> dict[str, int]:
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.execute(
                text(
                    "SELECT coalesce(sum(committed_micro_inr),0) AS committed, "
                    "coalesce(sum(reserved_micro_inr),0) AS reserved, "
                    "coalesce(sum(unknown_micro_inr),0) AS unknown, "
                    "coalesce(sum(overrun_micro_inr),0) AS overrun FROM ai_budget_counters"
                )
            )
        ).one()
    return dict(row._mapping)


async def parse_quota_used(redis: Any, account: uuid.UUID) -> int:
    """Shared Redis IST-day counter for job parsing, per account (never per role or session)."""
    pattern = f"ai:quota:{JOB_PARSE_DAILY.name}:{quota._account_digest(account)}:*"
    total = 0
    async for key in redis.scan_iter(match=pattern):
        total += int(await redis.get(key) or 0)
    return total


async def all_business_zero(sessionmaker: Any) -> None:
    counts = await business_counts(sessionmaker)
    assert set(counts.values()) == {0}, counts


def _settings(env: dict[str, Any]) -> Any:
    return env["settings"]


@pytest.fixture
async def env(
    test_settings: Any, sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> Any:
    await quota_redis.delete("ai:circuit:sarvam:stt", "ai:circuit:sarvam:job_parse")
    refs = await reference_data(sessionmaker)
    state = {
        "sessionmaker": sessionmaker,
        "settings": settings_for(test_settings),
        "clock": FixedClock(NOW),
        "refs": refs,
        "redis": quota_redis,
    }
    yield state
    await quota_redis.delete("ai:circuit:sarvam:stt", "ai:circuit:sarvam:job_parse")


def _happy_stt(transcript: str, language: str) -> Wire:
    return Wire(lambda _r: stt_response(transcript, language))


async def _draft_from(
    client: Any, env: dict[str, Any], who: Any, text_: str, key: str
) -> dict[str, Any]:
    response = await parse_call(client, _settings(env), who, env["clock"], text_=text_, key=key)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# ===== WF-01 Odia successful journey


async def test_wf01_odia_transcript_yields_an_editable_draft_and_nothing_else(env: Any) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(OR_TRANSCRIPT, "od-IN")
    llm = Wire(lambda _r: llm_response(extraction(language_detected="or")))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        transcribed = await stt_call(
            client, _settings(env), who, env["clock"], language="or", key="wf01-stt"
        )
        assert transcribed.status_code == 200, transcribed.text
        t = transcribed.json()
        assert t["locale"] == "or" and t["requested_language"] == "od-IN"
        assert t["detected_language"] == "od-IN" and t["review_required"] is False
        draft_body = await _draft_from(client, env, who, t["transcript"], "wf01-parse")
    assert draft_body["status"] == "draft"
    draft = draft_body["draft"]
    assert draft["wage_per_day_paise"] == 80000 and draft["job_type"] == "per_day"
    assert draft["start_date"] == "2027-01-04" and draft["end_time"] == "17:00:00"
    assert draft_body["references"]["trade"]["status"] == "exact"
    # The whole journey: one STT call, one parse call, and no business effect.
    assert stt.count == 1 and llm.count == 1
    assert stt.transaction_open_at_send == [False] and llm.transaction_open_at_send == [False]
    await all_business_zero(sm)
    assert (await ai_counts(sm))["ai_reservations"] == 2


# ===== WF-02 Hindi with correction


async def test_wf02_hindi_correction_reaches_the_wire_and_the_obsolete_text_does_not(
    env: Any,
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])

    def respond(request: httpx.Request) -> httpx.Response:
        # The suggestion follows the material value the request actually carries.
        wage = 800 if "800" in sent(request) else 600
        return llm_response(extraction(language_detected="hi", wage_per_day_rupees=wage))

    stt = _happy_stt(HI_OBSOLETE, "hi-IN")
    llm = Wire(respond)
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        transcribed = await stt_call(
            client, _settings(env), who, env["clock"], language="hi", key="wf02-stt"
        )
        assert transcribed.status_code == 200, transcribed.text
        assert transcribed.json()["transcript"] == HI_OBSOLETE
        # The employer corrects the wage in the transcript and submits only the corrected text.
        drafted = await _draft_from(client, env, who, HI_CORRECTED, "wf02-parse")
    assert drafted["draft"]["wage_per_day_paise"] == 80000  # corrected, not the obsolete 60000
    assert stt.count == 1, "exactly one intended STT operation"
    assert llm.count == 1
    wire_text = sent(llm.requests[0])
    assert HI_CORRECTED in wire_text  # the corrected text, after redaction, reached the model
    assert HI_OBSOLETE not in wire_text and "₹600" not in wire_text  # obsolete value never sent
    await all_business_zero(sm)


# ===== WF-03 English successful journey


async def test_wf03_english_speech_yields_a_validated_draft_with_canonical_references(
    env: Any,
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(lambda _r: llm_response(extraction()))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(client, _settings(env), who, env["clock"], language="en", key="wf03-stt")
        ).json()
        body = await _draft_from(client, env, who, t["transcript"], "wf03-parse")
    assert body["status"] == "draft" and body["draft"]["status"] == "draft"
    refs = body["references"]
    assert refs["trade"]["id"] == str(env["refs"]["trade"]) and refs["trade"]["status"] == "exact"
    assert refs["state"]["status"] == "exact" and refs["district"]["status"] == "exact"
    assert refs["block"]["status"] == "exact"
    # Ordinary business validation accepts the mapped body, without creating anything.
    mapped = job_from_draft(body["draft"], refs)
    JobCreate.model_validate(mapped)
    await all_business_zero(sm)


# ===== WF-04 language mismatch / undetermined


@pytest.mark.parametrize(
    ("detected", "reason"),
    [("en-IN", "language_mismatch"), (None, "language_undetermined")],
    ids=["mismatch", "undetermined"],
)
async def test_wf04_language_mismatch_or_undetermined_needs_review_and_never_auto_parses(
    env: Any, detected: str | None, reason: str
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = Wire(lambda _r: stt_response(EN_TRANSCRIPT, detected))
    llm = Wire(lambda _r: llm_response(extraction(language_detected="en")))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        transcribed = await stt_call(
            client, _settings(env), who, env["clock"], language="hi", key=f"wf04-{reason}"
        )
        assert transcribed.status_code == 200, transcribed.text
        t = transcribed.json()
        assert t["review_required"] is True and t["review_reason"] == reason
        # STT success alone produced no language-model request.
        assert llm.count == 0
        # The employer confirms the displayed text; only then is the authorised parse permitted.
        body = await _draft_from(client, env, who, t["transcript"], f"wf04-parse-{reason}")
    assert llm.count == 1 and stt.count == 1, "no automatic retranscription"
    assert sent(llm.requests[0]).count(EN_TRANSCRIPT) == 1  # the confirmed text, unchanged
    assert body["status"] == "draft"
    await all_business_zero(sm)


# ===== WF-05 parsing unavailable, manual fallback


async def test_wf05_expired_parse_price_keeps_stt_and_manual_creation_available(env: Any) -> None:
    sm = env["sessionmaker"]
    # Only the real, expired introductory LLM price exists. No successor is seeded.
    await prepare_catalogue(sm, successor_llm=False)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(lambda _r: llm_response(extraction()))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(client, _settings(env), who, env["clock"], language="en", key="wf05-stt")
        ).json()
        refused = await parse_call(
            client, _settings(env), who, env["clock"], text_=t["transcript"], key="wf05-parse"
        )
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["code"] == "AI_UNAVAILABLE"
        # Manual creation still works with no second recording and no parsing.
        manual = job_body(env["refs"], start_date="2027-01-05", end_date="2027-01-05")
        created = await create_call(
            client, _settings(env), who, env["clock"], manual, "wf05-manual"
        )
    assert created.status_code == 201, created.text
    assert stt.count == 1, "no second recording is required and none was made"
    assert llm.count == 0, "an expired price admits no provider submission"
    rows = await reservations(sm)
    assert [r["feature"] for r in rows] == ["stt"], "no parsing reservation was ever created"
    assert rows[0]["state"] == "committed" and rows[0]["actual_micro_inr"] is not None
    assert (await business_counts(sm))["jobs"] == 1
    assert await parse_quota_used(env["redis"], who[0]) == 0


# ===== WF-06 ambiguous wage and worker quantity


@pytest.mark.parametrize(
    ("scope", "wage", "expect_wage"),
    [
        (None, 800, 80000),  # ambiguous total: the number is kept, unscoped, and flagged
        ("per_worker", 800, 80000),  # clearly stated per-worker: never multiplied for three workers
        ("group_total", 2400, None),  # a group total: never divided, left unset and reported
    ],
    ids=["ambiguous_total", "per_worker_stated", "group_total"],
)
async def test_wf06_three_workers_never_change_wage_and_always_need_review(
    env: Any, scope: str | None, wage: int, expect_wage: int | None
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(
        lambda _r: llm_response(
            extraction(workers_needed=3, wage_scope=scope, wage_per_day_rupees=wage)
        )
    )
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(
                client, _settings(env), who, env["clock"], language="en", key=f"wf06-{scope}-stt"
            )
        ).json()
        body = await _draft_from(client, env, who, t["transcript"], f"wf06-{scope}-parse")
    draft = body["draft"]
    assert draft["requested_worker_count"] == 3
    assert "one_worker_per_job" in draft["warnings"]
    assert draft["status"] == "review_required"
    assert draft["wage_per_day_paise"] == expect_wage, "never multiplied or divided by the count"
    if scope is None:
        assert (
            "wage_scope_required" in draft["warnings"] and "wage_scope" in draft["uncertain_fields"]
        )
    if scope == "group_total":
        assert "wage_per_worker" in draft["missing_fields"]
    assert "worker_count_resolution" in draft["employer_selections_required"]
    await all_business_zero(sm)  # no automatic job creation from three workers


# ===== WF-07 overnight shift


async def test_wf07_overnight_shift_is_flagged_not_moved_and_refused_by_job_creation(
    env: Any,
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(lambda _r: llm_response(extraction(start_time="22:00", end_time="06:00")))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(client, _settings(env), who, env["clock"], language="en", key="wf07-stt")
        ).json()
        body = await _draft_from(client, env, who, t["transcript"], "wf07-parse")
        draft = body["draft"]
        assert draft["status"] == "review_required"
        assert "end_time_not_after_start" in draft["warnings"]
        # No date was moved and no time was invented: the stated window is shown as given.
        assert draft["start_date"] == "2027-01-04" and draft["end_date"] == "2027-01-04"
        assert draft["start_time"] == "22:00:00" and draft["end_time"] == "06:00:00"
        shift = job_from_draft(draft, body["references"])
        refused = await create_call(client, _settings(env), who, env["clock"], shift, "wf07-create")
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["code"] == "VALIDATION_FAILED"
    await all_business_zero(sm)


# ===== WF-08 invalid or unsupported geography


@pytest.mark.parametrize(
    ("location", "field", "statuses"),
    [
        (
            {"state": "Odisha", "district": "Cuttack", "block": None, "locality": None},
            "district",
            {"unknown", "missing", "unsupported_geography"},
        ),
        (
            {"state": None, "district": "Khordha", "block": None, "locality": None},
            "district",
            {"ambiguous"},
        ),
        (
            {"state": "Odisha", "district": "Khordha", "block": "Pipili", "locality": None},
            "block",
            {"contradictory"},
        ),
        (
            {"state": "Bihar", "district": "Patna", "block": None, "locality": None},
            "state",
            {"inactive", "unsupported_geography"},
        ),
    ],
    ids=["unknown_district", "ambiguous_district", "block_district_mismatch", "inactive_state"],
)
async def test_wf08_unsupported_or_ambiguous_location_is_never_fabricated(
    env: Any, location: dict[str, Any], field: str, statuses: set[str]
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    await add_geography_fixtures(sm, env["refs"])
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(lambda _r: llm_response(extraction(location_text=location)))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(
                client, _settings(env), who, env["clock"], language="en", key=f"wf08-{field}-stt"
            )
        ).json()
        body = await _draft_from(client, env, who, t["transcript"], f"wf08-{field}-parse")
    resolved = body["references"][field]
    assert resolved["status"] in statuses, resolved
    assert resolved["id"] is None, "no UUID is fabricated for an unresolved location"
    # The draft never carries a worksite identifier, an address or coordinates.
    flat = json.dumps(body["draft"])
    assert "address" not in flat and "latitude" not in flat and "state_id" not in flat
    # A draft with an unresolved location is not complete: the client cannot build a JobCreate.
    assert body["draft"]["status"] != "draft", body["draft"]
    with pytest.raises(ValueError):
        job_from_draft(body["draft"], body["references"])
    await all_business_zero(sm)


# ===== WF-09 confidential transcript


SENSITIVE = (
    "Call the mason on +91 98765 43210 or pay ravi.kumar@okaxis. "
    "Work at House No. 45A, Kalinga Road. One-time code 482913 for the worker. "
    "Two masons needed for tiling work."
)


async def test_wf09_sensitive_values_are_redacted_before_the_model_and_absent_from_records(
    env: Any, capfd: Any
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    llm = Wire(lambda _r: llm_response(extraction()))
    app = make_app(_settings(env), env["clock"], llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        body = await _draft_from(client, env, who, SENSITIVE, "wf09-parse")
    assert body["status"] == "draft"
    assert llm.count == 1
    wire_text = sent(llm.requests[0])
    for raw in ("98765", "43210", "ravi.kumar", "okaxis", "45A", "Kalinga Road", "482913"):
        assert raw not in wire_text, f"{raw!r} reached the model"
    assert "[phone]" in wire_text and "[payment-id]" in wire_text and "[address]" in wire_text
    assert "[redacted]" in wire_text  # the one-time code
    # No raw value is persisted in any audit, outbox, idempotency, AI or notification table.
    leaks = {}
    async with UnitOfWork(sm) as uow:
        for table in (
            "audit_log",
            "outbox_events",
            "idempotency_keys",
            "ai_attempts",
            "ai_reservations",
            "ai_budget_counters",
            "ai_price_versions",
            "notifications",
        ):
            for raw in ("98765", "ravi.kumar", "okaxis", "45A", "482913"):
                count = (
                    await uow.session.execute(
                        text(f"SELECT count(*) FROM {table} WHERE {table}::text LIKE :v"),  # noqa: S608
                        {"v": f"%{raw}%"},
                    )
                ).scalar_one()
                if count:
                    leaks[f"{table}:{raw}"] = count
    assert leaks == {}
    out = capfd.readouterr()
    for raw in ("98765", "ravi.kumar", "okaxis", "45A", "482913"):
        assert raw not in out.out and raw not in out.err, f"{raw!r} reached process output"


async def test_wf09_residual_sensitive_content_is_refused_before_any_provider_call(
    env: Any,
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    llm = Wire(lambda _r: llm_response(extraction()))
    app = make_app(_settings(env), env["clock"], llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await parse_call(
            client,
            _settings(env),
            who,
            env["clock"],
            text_="Two masons. Photo metadata GPS: attached for the site.",
            key="wf09-residual",
        )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    assert llm.count == 0
    assert await reservations(sm) == []


# ===== WF-10 repeated parsing, no repeated STT


async def test_wf10_identical_replay_is_not_charged_and_a_changed_intent_is_charged_normally(
    env: Any,
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(lambda _r: llm_response(extraction()))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(client, _settings(env), who, env["clock"], language="en", key="wf10-stt")
        ).json()
        first = await parse_call(
            client, _settings(env), who, env["clock"], text_=t["transcript"], key="wf10-a"
        )
        assert first.status_code == 200
        committed_before = (await budget_totals(sm))["committed"]
        quota_before = await parse_quota_used(env["redis"], who[0])
        # Identical logical replay under the same key: refused, never resubmitted, never charged.
        replay = await parse_call(
            client, _settings(env), who, env["clock"], text_=t["transcript"], key="wf10-a"
        )
        assert replay.status_code == 503 and replay.json()["error"]["code"] == "AI_UNAVAILABLE"
        # A changed intent under a new key is an ordinary, independently charged parse.
        changed = await parse_call(
            client,
            _settings(env),
            who,
            env["clock"],
            text_=t["transcript"] + " Please make it eight hours",
            key="wf10-b",
        )
        assert changed.status_code == 200, changed.text
    assert stt.count == 1, "no repeated transcription in any path"
    assert llm.count == 2, "the replay sent nothing; only the changed intent reached the model"
    assert await parse_quota_used(env["redis"], who[0]) == quota_before + 1
    assert (await budget_totals(sm))["committed"] > committed_before
    states = [r["feature"] + ":" + r["state"] for r in await reservations(sm)]
    assert states.count("stt:committed") == 1
    assert states.count("job_parse:committed") == 2
    assert all(s.split(":")[1] in {"committed"} for s in states), states


# ===== WF-11 role switch between stages


async def test_wf11_role_switch_before_parsing_refuses_and_adds_no_expenditure(env: Any) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(lambda _r: llm_response(extraction()))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(client, _settings(env), who, env["clock"], language="en", key="wf11-stt")
        ).json()
        spent_before = await ai_counts(sm)
        # The account's employer role leaves active status and a worker role becomes active.
        async with UnitOfWork(sm) as uow:
            row = (
                await uow.session.execute(
                    select(UserRoleAssignment).where(
                        UserRoleAssignment.user_id == who[0], UserRoleAssignment.role == "employer"
                    )
                )
            ).scalar_one()
            row.role_status = "incomplete"
            uow.session.raw.add(
                UserRoleAssignment(user_id=who[0], role="worker", role_status="active")
            )
        refused = await parse_call(
            client, _settings(env), who, env["clock"], text_=t["transcript"], key="wf11-parse"
        )
    assert refused.status_code == 403, refused.text
    assert llm.count == 0
    assert await ai_counts(sm) == spent_before, "no AI expenditure or reservation after the switch"
    await all_business_zero(sm)


# ===== WF-12 consent withdrawal between stages


async def test_wf12_withdrawing_ai_processing_stops_parsing_and_manual_text_is_refused_too(
    env: Any,
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(lambda _r: llm_response(extraction()))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(
                client, _settings(env), who, env["clock"], language="en", key="wf12a-stt"
            )
        ).json()
        await consent.withdraw(
            sm,
            env["clock"],
            account=who[0],
            purpose=consent.PURPOSE_AI_PROCESSING,
            ip_hash="0" * 64,
            agent="synthetic-e2e",
        )
        voice = await parse_call(
            client, _settings(env), who, env["clock"], text_=t["transcript"], key="wf12a-v"
        )
        typed = await parse_call(
            client,
            _settings(env),
            who,
            env["clock"],
            text_=t["transcript"],
            key="wf12a-t",
            source="typed",
        )
    assert voice.status_code == 403 and voice.json()["error"]["code"] == "AI_CONSENT_REQUIRED"
    assert typed.status_code == 403, "typed text also needs AI_PROCESSING: it is a provider call"
    assert llm.count == 0


async def test_wf12_withdrawing_voice_processing_refuses_only_the_linked_voice_continuation(
    env: Any,
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(lambda _r: llm_response(extraction()))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(
                client, _settings(env), who, env["clock"], language="en", key="wf12b-stt"
            )
        ).json()
        await consent.withdraw(
            sm,
            env["clock"],
            account=who[0],
            purpose=consent.PURPOSE_VOICE_PROCESSING,
            ip_hash="0" * 64,
            agent="synthetic-e2e",
        )
        linked = await parse_call(
            client, _settings(env), who, env["clock"], text_=t["transcript"], key="wf12b-v"
        )
        manual = await parse_call(
            client,
            _settings(env),
            who,
            env["clock"],
            text_="Two masons for tiling, 800 a day.",
            key="wf12b-t",
            source="typed",
        )
    assert linked.status_code == 403 and linked.json()["error"]["code"] == "AI_CONSENT_REQUIRED"
    assert manual.status_code == 200, "ordinary manual text does not depend on voice consent"
    assert llm.count == 1


# ===== WF-13 concurrent duplicate parsing


async def test_wf13_concurrent_duplicate_is_never_resubmitted_and_other_accounts_are_isolated(
    env: Any,
) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    first_employer = await new_employer(sm, env["refs"])
    second_employer = await new_employer(sm, env["refs"])
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def respond(_r: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()  # the first submission is now in flight at the network boundary
            await release.wait()  # held open until the duplicate has been answered
        return llm_response(extraction())

    llm = Wire(respond)
    app = make_app(_settings(env), env["clock"], llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        settings = _settings(env)
        in_flight = asyncio.create_task(
            parse_call(
                client, settings, first_employer, env["clock"], text_=EN_TRANSCRIPT, key="wf13-same"
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=20)
        duplicate = await parse_call(
            client, settings, first_employer, env["clock"], text_=EN_TRANSCRIPT, key="wf13-same"
        )
        other = await parse_call(
            client, settings, second_employer, env["clock"], text_=EN_TRANSCRIPT, key="wf13-same"
        )
        release.set()
        first = await in_flight
    assert duplicate.status_code == 503 and duplicate.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert first.status_code == 200, first.text
    assert other.status_code == 200, "the same key under another account is a different operation"
    assert llm.count == 2, "one submission for the duplicate pair and one for the other account"
    assert await parse_quota_used(env["redis"], first_employer[0]) == 1
    assert await parse_quota_used(env["redis"], second_employer[0]) == 1
    totals = await budget_totals(sm)
    assert min(totals.values()) >= 0, totals
    parse_rows = [r for r in await reservations(sm) if r["feature"] == "job_parse"]
    assert len(parse_rows) == 2 and all(r["state"] == "committed" for r in parse_rows)


# ===== WF-14 ambiguous provider outcome


async def test_wf14_timeout_after_submission_is_unknown_held_and_never_retried(env: Any) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic read timeout after submission", request=request)

    llm = Wire(timeout)
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(client, _settings(env), who, env["clock"], language="en", key="wf14-stt")
        ).json()
        outcome = await parse_call(
            client, _settings(env), who, env["clock"], text_=t["transcript"], key="wf14-parse"
        )
    assert outcome.status_code == 503 and outcome.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert "draft" not in outcome.json(), "no fabricated draft"
    assert llm.count == 1, "no automatic ambiguous retry"
    assert stt.count == 1, "no automatic repeated transcription"
    states = {r["feature"]: r["state"] for r in await reservations(sm)}
    assert states == {"stt": "committed", "job_parse": "unknown"}
    parse_row = next(r for r in await reservations(sm) if r["feature"] == "job_parse")
    assert parse_row["actual_micro_inr"] is None, (
        "no settlement was recorded for the unknown outcome"
    )
    assert (await attempts(sm)) == ["succeeded", "unknown"]
    totals = await budget_totals(sm)
    assert totals["unknown"] > 0, "the exposure stays held"
    await all_business_zero(sm)


# ===== WF-15 explicit employer job creation


async def test_wf15_explicit_employer_submission_persists_one_valid_job(env: Any) -> None:
    sm = env["sessionmaker"]
    refs = env["refs"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, refs)
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(lambda _r: llm_response(extraction()))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(client, _settings(env), who, env["clock"], language="en", key="wf15-stt")
        ).json()
        body = await _draft_from(client, env, who, t["transcript"], "wf15-parse")
        assert body["status"] == "draft"
        assert set((await business_counts(sm)).values()) == {0}  # nothing before the employer acts
        job = job_from_draft(
            body["draft"],
            body["references"],
            address_text="Plot 14, near Balakati bus stop",
            funding_plan="full_upfront",
        )
        created = await create_call(client, _settings(env), who, env["clock"], job, "wf15-create")
    assert created.status_code == 201, created.text
    assert stt.count == 1 and llm.count == 1
    assert stt.transaction_open_at_send == [False] and llm.transaction_open_at_send == [False]
    counts = await business_counts(sm)
    assert counts["jobs"] == 1
    assert counts["booking_assignments"] == 0 and counts["escrow_tranches"] == 0
    assert counts["payment_operations"] == 0 and counts["honour_events"] == 0
    async with UnitOfWork(sm) as uow:
        row = (await uow.session.execute(select(Job))).scalars().one()
    assert row.employer_id == who[0]
    assert row.trade_id == refs["trade"] and row.state_id == refs["state"]
    assert row.district_id == refs["district"] and row.block_id == refs["block"]
    assert row.job_type == "per_day" and row.wage_per_day_paise == 80000
    assert row.rate_per_hour_paise is None
    assert row.start_date == dt.date(2027, 1, 4) and row.end_date == dt.date(2027, 1, 4)
    assert row.start_time == dt.time(9, 0) and row.shift_end_time == dt.time(17, 0)
    assert row.funding_plan == "full_upfront" and row.workers_needed == 1
    assert row.status == "OPEN"
    assert row.site_latitude is None and row.site_longitude is None


# ===== WF-16 AI draft without submission


async def test_wf16_a_complete_draft_without_submission_changes_no_business_state(env: Any) -> None:
    sm = env["sessionmaker"]
    await prepare_catalogue(sm, successor_llm=True)
    who = await new_employer(sm, env["refs"])
    stt = _happy_stt(EN_TRANSCRIPT, "en-IN")
    llm = Wire(lambda _r: llm_response(extraction()))
    app = make_app(_settings(env), env["clock"], stt=stt, llm=llm)
    async with app.router.lifespan_context(app), client_for(app) as client:
        t = (
            await stt_call(client, _settings(env), who, env["clock"], language="en", key="wf16-stt")
        ).json()
        body = await _draft_from(client, env, who, t["transcript"], "wf16-parse")
    assert body["status"] == "draft"
    await all_business_zero(
        sm
    )  # jobs, requests, assignments, bookings, escrow, honour, notifications
    states = sorted(r["feature"] + ":" + r["state"] for r in await reservations(sm))
    assert states == ["job_parse:committed", "stt:committed"], "legitimate AI accounting only"
