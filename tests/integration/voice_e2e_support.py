"""Shared harness for the Batch 19C-3 voice-flow end-to-end workflows (WF-01 to WF-16).

What is real: the ASGI application (``create_app``), authentication and role checks, consent,
PostgreSQL, Redis, quota and budget, price-version admission, the real Sarvam STT and Sarvam LLM
adapters, reference resolution, structured validation, and ordinary ``POST /jobs``.

What is mocked: only the outbound HTTP boundary (``httpx.MockTransport``), which returns synthetic
provider responses. Every wire request is recorded together with whether a database transaction
was open when it was sent. No live provider is ever called.

Pricing: the approved Sarvam-105B introductory LLM price expired at 2027-01-01T00:00:00+05:30 and
is never extended. Successful parse paths use ``synthetic_successor_llm_prices``: explicitly
labelled, test-only versions, never seeded into production and never described as verified
rates. The expired-price path (WF-05) uses only the real expired introductory versions.
"""

from __future__ import annotations

import datetime as dt
import inspect
import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.uow import UnitOfWork, in_transaction
from app.main import create_app
from app.modules.ai import consent, repository
from app.modules.ai.pricing import (
    IST,
    BillingUnit,
    Feature,
    PriceVersion,
    sarvam_105b_intro_versions,
    sarvam_saaras_v4_stt_versions,
)
from app.modules.ai.sarvam.provider import SarvamJobParseProvider, SarvamSpeechProvider
from app.modules.ai.sarvam.transport import RetryPolicy, SarvamTransport
from app.modules.reference.seed import run_seed
from sqlalchemy import text

from tests.integration.ai_consent_support import grant_ai, seed_wage_ceiling
from tests.integration.jobs_support import app_settings, headers, make_employer

#: The application's current date (owner clock correction, 2 January 2027). Never system time.
NOW = dt.datetime(2027, 1, 2, 10, 0, tzinfo=IST)
INTRO_LLM_EXPIRY = dt.datetime(2027, 1, 1, 0, 0, tzinfo=IST)
SYNTHETIC_SUCCESSOR_SOURCE = "https://example.invalid/synthetic-test-only-price"
PATH_STT = "/api/v1/ai/stt"
PATH_PARSE = "/api/v1/ai/job-parse"
PATH_JOBS = "/api/v1/jobs"
PROVIDER_LANGUAGE = {"or": "od-IN", "hi": "hi-IN", "en": "en-IN"}

#: Tables whose row counts the workflows compare. Business tables must not change in drafting.
BUSINESS_TABLES = (
    "jobs",
    "job_requests",
    "job_interests",
    "booking_assignments",
    "booking_reservations",
    "escrow_tranches",
    "payment_operations",
    "payment_captures",
    "external_payment_records",
    "honour_events",
    "notifications",
    "notification_deliveries",
    "ai_suggestions",
)
AI_TABLES = ("ai_reservations", "ai_attempts", "ai_budget_counters")


class FixedClock(FrozenClock):
    """A controlled application clock. ``now`` is stable for the whole test."""

    async def sleep(self, seconds: float) -> None:  # pragma: no cover - sleep never used here
        return None


# ------------------------------------------------------------------ synthetic provider responses


def stt_response(transcript: str, language: str | None) -> httpx.Response:
    payload: dict[str, Any] = {"request_id": "synthetic-stt", "transcript": transcript}
    if language is not None:
        payload["language_code"] = language
    return httpx.Response(200, content=json.dumps(payload).encode())


def llm_response(
    content: str, *, prompt_tokens: int = 300, completion_tokens: int = 120
) -> httpx.Response:
    payload = {
        "id": "chat-synthetic",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
    return httpx.Response(200, content=json.dumps(payload).encode())


# ------------------------------------------------------------------ recording wire


class Wire:
    """Records every request at the network boundary and the transaction state at send."""

    def __init__(self, respond: Callable[[httpx.Request], Any] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.transaction_open_at_send: list[bool] = []
        self._respond = respond

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.transaction_open_at_send.append(in_transaction())
        if self._respond is None:
            raise AssertionError("unscripted provider call")
        result = self._respond(request)
        if inspect.isawaitable(result):
            result = await result  # a responder may hold a call open to force a race
        if isinstance(result, BaseException):
            raise result
        assert isinstance(result, httpx.Response)
        return result

    @property
    def count(self) -> int:
        return len(self.requests)


def _no_sleep_factory() -> Callable[[float], Any]:
    async def no_sleep(_: float) -> None:
        return None

    return no_sleep


def stt_provider(wire: Wire) -> SarvamSpeechProvider:
    transport = SarvamTransport(
        api_key="synthetic-key-not-real",
        transport=httpx.MockTransport(wire),
        retry=RetryPolicy(max_attempts=2, backoff_seconds=0.0),
        sleep=_no_sleep_factory(),
    )
    return SarvamSpeechProvider(transport)


def llm_provider(wire: Wire) -> SarvamJobParseProvider:
    transport = SarvamTransport(
        api_key="synthetic-key-not-real",
        transport=httpx.MockTransport(wire),
        retry=RetryPolicy(max_attempts=2),
        sleep=_no_sleep_factory(),
    )
    return SarvamJobParseProvider(transport)


# ------------------------------------------------------------------ catalogue and accounts


def synthetic_successor_llm_prices(
    verified_on: dt.date = dt.date(2027, 1, 2),
) -> list[PriceVersion]:
    """Test-only successor for job parsing, effective from the expiry instant of the intro price.

    Labelled ``synthetic-e2e`` everywhere. Rates mirror the introductory shape so the cost maths is
    exercised; they are not a verified 2027 rate and must never be activated in production.
    """
    return [
        PriceVersion(
            version_id="synthetic-e2e-job-parse-successor-2027",
            provider="sarvam",
            model="sarvam-105b",
            feature=Feature.JOB_PARSE,
            billing_unit=BillingUnit.PER_MILLION_TOKENS,
            currency="INR",
            effective_from=INTRO_LLM_EXPIRY,
            expires_at=None,
            verified_on=verified_on,
            source_url=SYNTHETIC_SUCCESSOR_SOURCE,
            input_rate_micro_inr=10_000_000,
            cached_input_rate_micro_inr=250_000,
            output_rate_micro_inr=25_000_000,
        )
    ]


async def prepare_catalogue(
    sessionmaker: Any, *, successor_llm: bool, successor_verified_on: dt.date | None = None
) -> None:
    """Seed settings and prices. STT is always priced; the LLM is the real expired intro unless
    ``successor_llm`` adds the synthetic test-only successor."""
    await run_seed(sessionmaker)
    await seed_wage_ceiling(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_saaras_v4_stt_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)
        if successor_llm:
            for version in synthetic_successor_llm_prices(
                successor_verified_on or dt.date(2027, 1, 2)
            ):
                await repository.insert_price_version(uow.session, version)


async def new_employer(
    sessionmaker: Any,
    refs: dict[str, uuid.UUID],
    *,
    voice: bool = True,
    ai: bool = True,
) -> tuple[uuid.UUID, uuid.UUID]:
    account, session_id = await make_employer(sessionmaker, now=NOW, refs=refs)
    if ai:
        await grant_ai(sessionmaker, account=account, now=NOW)
    if voice:
        await grant_ai(
            sessionmaker, account=account, purpose=consent.PURPOSE_VOICE_PROCESSING, now=NOW
        )
    return account, session_id


def auth_headers(
    settings: Settings, who: tuple[uuid.UUID, uuid.UUID], clock: FixedClock, key: str | None = None
) -> dict[str, str]:
    out = headers(settings, who[0], who[1], clock)
    if key is not None:
        out["Idempotency-Key"] = f"synthetic-{key}"  # API requires at least 8 characters
    return out


def make_app(
    settings: Settings,
    clock: FixedClock,
    *,
    stt: Wire | None = None,
    llm: Wire | None = None,
    enabled: bool = True,
    database_url: str | None = None,
) -> Any:
    updates: dict[str, Any] = {"ai_enabled": enabled}
    if database_url is not None:
        updates["database_url"] = database_url
    app = create_app(settings.model_copy(update=updates), clock=clock)
    app.state.stt_provider = stt_provider(stt) if stt is not None else None
    app.state.llm_provider = llm_provider(llm) if llm is not None else None
    return app


async def add_geography_fixtures(sm: Any, refs: dict[str, uuid.UUID]) -> None:
    """Adds a second Khordha (ambiguity), a Pipili under Puri (mismatch) and inactive Bihar."""
    from app.db.models.reference import Block, District, State

    async with UnitOfWork(sm) as uow:
        jharkhand, puri = uuid.uuid4(), uuid.uuid4()
        bihar, patna = uuid.uuid4(), uuid.uuid4()
        uow.session.raw.add(State(id=jharkhand, code="JH", name_en="Jharkhand"))
        uow.session.raw.add(State(id=bihar, code="BR", name_en="Bihar", is_active=False))
        await uow.session.flush()
        uow.session.raw.add(District(id=uuid.uuid4(), state_id=jharkhand, name_en="Khordha"))
        uow.session.raw.add(District(id=puri, state_id=refs["state"], name_en="Puri"))
        uow.session.raw.add(District(id=patna, state_id=bihar, name_en="Patna", is_active=False))
        await uow.session.flush()
        uow.session.raw.add(Block(id=uuid.uuid4(), district_id=puri, name_en="Pipili"))


def settings_for(test_settings: Settings) -> Settings:
    return app_settings(test_settings)


# ------------------------------------------------------------------ business-state accounting


async def table_counts(sessionmaker: Any, tables: tuple[str, ...]) -> dict[str, int]:
    """Exact row counts for a fixed whitelist of table names (never caller-supplied SQL)."""
    allowed = set(BUSINESS_TABLES) | set(AI_TABLES) | {"audit_log", "idempotency_keys"}
    out: dict[str, int] = {}
    async with UnitOfWork(sessionmaker) as uow:
        for name in tables:
            if name not in allowed:
                raise ValueError(f"table not in the whitelist: {name}")
            out[name] = (
                await uow.session.execute(text(f"SELECT count(*) FROM {name}"))  # noqa: S608  # whitelisted
            ).scalar_one()
    return out


async def business_counts(sessionmaker: Any) -> dict[str, int]:
    return await table_counts(sessionmaker, BUSINESS_TABLES)


async def ai_counts(sessionmaker: Any) -> dict[str, int]:
    return await table_counts(sessionmaker, AI_TABLES)


async def reservation_states(sessionmaker: Any) -> list[str]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = await uow.session.execute(
            text("SELECT state FROM ai_reservations ORDER BY created_at")
        )
        return [row[0] for row in rows]


async def attempt_states(sessionmaker: Any) -> list[str]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = await uow.session.execute(
            text("SELECT state FROM ai_attempts ORDER BY created_at, attempt_no")
        )
        return [row[0] for row in rows]


# ------------------------------------------------------------------ client behaviour


def job_from_draft(
    draft: dict[str, Any],
    references: dict[str, Any],
    *,
    address_text: str = "Plot 14, near Balakati bus stop",
    funding_plan: str = "full_upfront",
    corrections: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The employer client's mapping from an editable draft to ``JobCreate``.

    Reference IDs come only from the authoritative ``references`` block returned by the parse
    endpoint, and only when that resolution is exact or implied. The address is entered by the
    employer, never derived from a city or district. ``funding_plan`` is the employer's explicit
    selection. ``corrections`` are the employer's own edits, applied last.
    """
    resolved = {}
    for field in ("trade", "state", "district", "block"):
        item = references[field]
        if item["status"] not in ("exact", "implied") or item["id"] is None:
            raise ValueError(f"{field} is not resolved: {item['status']}")
        resolved[field] = item["id"]
    body: dict[str, Any] = {
        "title": draft["title"],
        "description": draft["description"],
        "trade_id": resolved["trade"],
        "job_type": draft["job_type"],
        "start_date": draft["start_date"],
        "end_date": draft["end_date"],
        "start_time": draft["start_time"],
        "shift_end_time": draft["end_time"],
        "state_id": resolved["state"],
        "district_id": resolved["district"],
        "block_id": resolved["block"],
        "address_text": address_text,
        "funding_plan": funding_plan,
    }
    if draft["job_type"] == "per_day":
        body["wage_per_day_paise"] = draft["wage_per_day_paise"]
    else:
        body["rate_per_hour_paise"] = draft["rate_per_hour_paise"]
        body["max_hours"] = draft["max_hours"]
    body.update(corrections or {})
    return body
