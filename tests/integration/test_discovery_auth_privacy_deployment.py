"""Prompt 11 §34 items 2, 9, 10: authorization, privacy and deployment.

Real ASGI clients exercise the exact endpoint surface; masking allowlists are
asserted as exact key sets; the scheduler manifest and production registry are
checked for parity; query plans are read from real PostgreSQL.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import httpx
import pytest
from app.core.clock import FrozenClock
from app.core.uow import UnitOfWork
from app.modules.auth.tokens import issue_access
from app.modules.discovery import eligibility
from app.modules.jobs.service import JobService, Principal
from app.modules.scheduler.handlers import production_registry
from app.modules.scheduler.manifest import IMPLEMENTED
from sqlalchemy import select, text

from tests.integration.discovery_support import (
    StubSettings,
    claim_and_run,
    make_worker_profile,
)
from tests.integration.jobs_support import (
    add_auth_session,
    app_settings,
    client_for,
    job_create_body,
    make_employer,
    reference_data,
)

NOW = dt.datetime(2026, 12, 10, 6, 0, tzinfo=dt.UTC)

pytestmark = pytest.mark.integration

#: The U-12 employer-visible candidate allowlist, as the production mask
#: emits it (photo as an approved file reference, honour and area grouped).
WORKER_MASK_KEYS = {
    "worker_user_id",
    "display_name",
    "photo",
    "area",
    "trades",
    "experience_years",
    "honour",
    "jobs_completed",
    "is_available",
}


async def _open_job(
    sessionmaker: Any,
    refs: dict[str, uuid.UUID],
    now: dt.datetime,
    employer_id: uuid.UUID | None = None,
) -> uuid.UUID:
    if employer_id is None:
        employer_id, _sid = await make_employer(sessionmaker, now=now, refs=refs)
    svc = JobService(sessionmaker, FrozenClock(now), StubSettings())
    principal = Principal(user_id=employer_id, session_id=uuid.uuid4())
    async with UnitOfWork(sessionmaker) as uow:
        created = await svc.create(uow.session, principal=principal, body=job_create_body(refs))
    return uuid.UUID(created["job"]["id"])


async def _client_env(sessionmaker: Any, test_settings: Any) -> tuple[Any, httpx.AsyncClient, Any]:
    """(app, client, clock) inside the app lifespan."""
    raise NotImplementedError


# ---------------------------------------------------------------------------
# §34 item 2: authorization matrix over the exact six endpoints
# ---------------------------------------------------------------------------


async def test_endpoint_authorization_matrix(
    sessionmaker: Any, test_settings: Any, truncate_tables: None
) -> None:
    from app.main import create_app
    from app.modules.reference.seed import run_seed

    await run_seed(sessionmaker)
    # Browsing is OFF by default (U-5): flip it on through the settings table
    # the app reads, exactly as a deployment would.
    from sqlalchemy import text as sql_text

    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            sql_text(
                "UPDATE settings SET value = 'true'::jsonb WHERE key = 'WORKER_BROWSE_ENABLED'"
            )
        )
    refs = await reference_data(sessionmaker)
    employer_id, employer_sid = await make_employer(sessionmaker, now=NOW, refs=refs)
    worker_id = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    worker_sid = uuid.uuid4()
    job_id = await _open_job(sessionmaker, refs, NOW, employer_id=employer_id)

    settings = app_settings(test_settings)
    clock = FrozenClock(NOW)
    app = create_app(settings, clock=clock)
    await add_auth_session(sessionmaker, worker_id, worker_sid, NOW)

    def token(roles: list[str], uid: uuid.UUID, sid: uuid.UUID) -> dict[str, str]:
        bearer = issue_access(settings, user_id=uid, session_id=sid, roles=roles, now=NOW)
        return {"Authorization": f"Bearer {bearer}"}

    employer_auth = token(["employer"], employer_id, employer_sid)
    worker_auth = token(["worker"], worker_id, worker_sid)

    async with app.router.lifespan_context(app), client_for(app) as client:
        # GET /workers/search: employer only.
        assert (await client.get("/api/v1/workers/search")).status_code == 401
        assert (await client.get("/api/v1/workers/search", headers=worker_auth)).status_code in {
            401,
            403,
        }
        ok = await client.get("/api/v1/workers/search", headers=employer_auth)
        assert ok.status_code == 200

        # GET /admin/workers/search rejects user credentials entirely.
        assert (
            await client.get("/api/v1/admin/workers/search", headers=employer_auth)
        ).status_code in {401, 403}

        # GET /jobs/feed: worker only, and it honors the browse gate.
        assert (await client.get("/api/v1/jobs/feed")).status_code == 401
        assert (await client.get("/api/v1/jobs/feed", headers=employer_auth)).status_code in {
            401,
            403,
        }
        feed = await client.get("/api/v1/jobs/feed", headers=worker_auth)
        assert feed.status_code == 200

        # POST/DELETE interest: worker only (mutations carry the platform's
        # Idempotency-Key header).
        idem = {"Idempotency-Key": str(uuid.uuid4())}
        assert (
            await client.post(
                f"/api/v1/jobs/{job_id}/interest",
                headers={**employer_auth, **idem},
            )
        ).status_code in {401, 403}
        posted = await client.post(
            f"/api/v1/jobs/{job_id}/interest",
            headers={**worker_auth, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert posted.status_code == 200
        assert posted.json()["status"] == "ACTIVE"

        # GET interests: the job's owner employer (404 for anyone else).
        assert (
            await client.get(f"/api/v1/jobs/{job_id}/interests", headers=worker_auth)
        ).status_code in {401, 403}
        other_id, other_sid = await make_employer(sessionmaker, now=NOW, refs=refs)
        other_auth = token(["employer"], other_id, other_sid)
        assert (
            await client.get(f"/api/v1/jobs/{job_id}/interests", headers=other_auth)
        ).status_code == 404
        mine = await client.get(f"/api/v1/jobs/{job_id}/interests", headers=employer_auth)
        assert mine.status_code == 200

        # Withdrawal stays possible for the worker.
        deleted = await client.delete(
            f"/api/v1/jobs/{job_id}/interest",
            headers={**worker_auth, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert deleted.status_code == 200
        assert deleted.json()["status"] == "WITHDRAWN"


async def test_ordinary_user_responses_never_expose_score_breakdown(
    sessionmaker: Any, test_settings: Any, truncate_tables: None
) -> None:
    from app.main import create_app
    from app.modules.reference.seed import run_seed

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer_id, employer_sid = await make_employer(sessionmaker, now=NOW, refs=refs)
    await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    settings = app_settings(test_settings)
    app = create_app(settings, clock=FrozenClock(NOW))
    bearer = issue_access(
        settings,
        user_id=employer_id,
        session_id=employer_sid,
        roles=["employer"],
        now=NOW,
    )
    employer_auth = {"Authorization": f"Bearer {bearer}"}

    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.get("/api/v1/workers/search", headers=employer_auth)
        assert response.status_code == 200
        body = response.json()
        assert body["items"], "expected at least one scored candidate"
        for item in body["items"]:
            assert set(item.keys()) == {"candidate"}
            assert set(item["candidate"].keys()) == WORKER_MASK_KEYS, (
                sorted(item["candidate"].keys()),
                sorted(WORKER_MASK_KEYS),
            )
        assert "score_breakdown" not in response.text


# ---------------------------------------------------------------------------
# §34 item 9: privacy (allowlist masking)
# ---------------------------------------------------------------------------


async def test_search_privacy_allowlist_on_real_service(
    sessionmaker: Any, truncate_tables: None
) -> None:
    from app.core.clock import FrozenClock
    from app.modules.discovery.service import DiscoveryService

    refs = await reference_data(sessionmaker)
    employer_id, _sid = await make_employer(sessionmaker, now=NOW, refs=refs)
    await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    svc = DiscoveryService(sessionmaker, FrozenClock(NOW), StubSettings())
    async with UnitOfWork(sessionmaker) as uow:
        result = await svc.search(
            uow.session,
            actor_user_id=employer_id,
            job_id=None,
            trade_id=None,
            district_id=None,
            block_id=None,
            pincode=None,
            min_honour=None,
            available_only=False,
            admin=False,
            cursor_keys=None,
            limit=20,
            now=NOW,
        )
    assert result["items"]
    for payload, _keys in result["items"]:
        assert set(payload.keys()) == {"candidate"}
        item = payload["candidate"]
        assert set(item.keys()) == WORKER_MASK_KEYS, (
            sorted(item.keys()),
            sorted(WORKER_MASK_KEYS),
        )
        # photo is represented by a file identifier, never a URL (U-12).
        assert item["photo"] is None or set(item["photo"].keys()) == {"photo_file_id"}
        assert set(item["honour"].keys()) == {"score", "label"}
        assert set(item["area"].keys()) == {"district", "block"}
        for trade in item["trades"]:
            assert set(trade.keys()) == {"trade_id", "name", "is_primary"}

    # The admin mirror exposes the breakdown — and ONLY the admin mirror.
    async with UnitOfWork(sessionmaker) as uow:
        admin_result = await svc.search(
            uow.session,
            actor_user_id=employer_id,
            job_id=None,
            trade_id=None,
            district_id=None,
            block_id=None,
            pincode=None,
            min_honour=None,
            available_only=False,
            admin=True,
            cursor_keys=None,
            limit=20,
            now=NOW,
        )
    assert admin_result["items"]
    for payload, _keys in admin_result["items"]:
        assert set(payload.keys()) == {"candidate", "score_breakdown"}
        breakdown = payload["score_breakdown"]
        assert set(breakdown.keys()) == {
            "honour",
            "proximity",
            "reliability",
            "response_speed",
            "experience",
            "newcomer_boost",
            "score",
        }, sorted(breakdown.keys())


# ---------------------------------------------------------------------------
# §34 item 10: deployment (manifest/registry parity + query plans)
# ---------------------------------------------------------------------------


def test_manifest_and_registry_cover_exactly_the_implemented_timers() -> None:
    registry = production_registry()
    registered = set(registry.types()) if hasattr(registry, "types") else None
    if registered is None:
        registered = set(getattr(registry, "_handlers", {}))
    assert registered == set(IMPLEMENTED)
    for action_type in ("MATCH_BLAST", "AVAILABILITY_EXPIRE", "INTEREST_BATCH_SUMMARY"):
        assert action_type in registered
    # Unsupported action types must never be silently implemented (§28).
    for unsupported in ("MATCH_AUTOEXPIRE", "INTEREST_PAYOUT", "FUNDING_DEADLINE"):
        assert unsupported not in registered


async def test_reliability_and_interest_queries_use_their_indexes(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """EXPLAIN evidence from real PostgreSQL: the migration's indexes are real."""

    async with UnitOfWork(sessionmaker) as uow:
        honour_plan = (
            (
                await uow.session.execute(
                    text(
                        """
                    EXPLAIN SELECT user_id FROM honour_events
                    WHERE created_at >= :start AND created_at < :end
                    """
                    ),
                    {"start": NOW - dt.timedelta(days=90), "end": NOW},
                )
            )
            .scalars()
            .all()
        )
        interest_plan = (
            (
                await uow.session.execute(
                    text(
                        """
                    EXPLAIN SELECT count(*) FROM job_interest_events
                    WHERE worker_id = :worker AND created_at >= :start
                      AND created_at < :end AND to_status = 'ACTIVE'
                    """
                    ),
                    {"worker": str(uuid.uuid4()), "start": NOW, "end": NOW + dt.timedelta(days=1)},
                )
            )
            .scalars()
            .all()
        )
    assert any("ix_honour_events_reliability_window" in line for line in honour_plan), honour_plan
    assert any("ix_job_interest_events_worker_time" in line for line in interest_plan), (
        interest_plan
    )


def test_eligibility_constants_pin_the_contract() -> None:
    """The E12/M6 factors are pinned: the 0.7 proximity may never change (U-4)."""
    from app.modules.discovery import ranking

    assert ranking.PROXIMITY_BLOCK == 1.0
    assert ranking.PROXIMITY_PINCODE == 0.7
    assert ranking.PROXIMITY_DISTRICT == 0.6
    assert ranking.PROXIMITY_OTHER == 0.2
    assert eligibility.TIER_ORDER == ("block", "district", "pincode")
    assert eligibility.REQUIRED_NOTICE_TYPES == ("terms", "privacy_notice")


async def test_discovery_notifications_materialize_via_the_real_publisher(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Prompt 11 outbox intents materialize through the unmodified publisher.

    The existing Prompt 07 ``OutboxPublisher`` is not bypassed: genuine
    ``match_blast.new_job``, ``interest.received`` and
    ``interest.batch_summary`` intents produce exactly the approved catalogue
    types with correct recipient ownership, distinct dedupe keys, localized
    templates in en/hi/or, and typed parameters. Re-processing never duplicates
    a logical notification, and no provider delivery is falsely claimed.
    """
    from app.db.models.trust_ops import Notification, ScheduledAction
    from app.modules.discovery.service import (
        EVENT_INTEREST_RECEIVED,
        EVENT_MATCH_BLAST,
        DiscoveryService,
    )
    from app.modules.reference.seed import run_seed
    from app.modules.scheduler import repository as scheduler_repository
    from app.workers.outbox_publisher import OutboxPublisher

    from tests.integration.test_scheduler_runtime_permissions import _FakeRedis

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    clock = frozen_clock
    now = clock.now()

    employer_id, _esid = await make_employer(sessionmaker, now=now, refs=refs)
    job_id = await _open_job(sessionmaker, refs, now, employer_id=employer_id)
    # The three interest workers are explicitly unavailable, which is the
    # binding blast requirement: blast eligibility can never admit them, so
    # their interest alerts cannot collide with blast recipients in the outbox
    # unique key. (They may still express interest, which requires no
    # availability.)
    i1, i2, i3, i4 = [
        await make_worker_profile(sessionmaker, now=now, refs=refs, is_available=False)
        for _ in range(4)
    ]
    # One available worker is the legitimate blast recipient.
    await make_worker_profile(sessionmaker, now=now, refs=refs)

    # Genuine intents through the real service/handler paths: the job creation
    # itself writes the durable MATCH_BLAST action, which the scheduler claims
    # and the registered handler executes (Mode A fencing, no direct core call).
    from tests.integration.discovery_support import StubSettings as _Stub

    blast_result = await claim_and_run(
        sessionmaker,
        clock,
        action_type="MATCH_BLAST",
        entity_id=job_id,
        settings=_Stub(MATCH_BLAST_SIZE=1),
    )
    assert blast_result["selected"], "the registered blast handler must select a worker"
    actual_blast_workers = [uuid.UUID(w) for w in blast_result["selected"]]

    svc = DiscoveryService(
        sessionmaker,
        clock,
        StubSettings(WORKER_BROWSE_ENABLED=True, INTERESTS_PER_WORKER_PER_DAY=20),
    )
    # Three distinct interest workers: individual alerts 1..3, no summary yet.
    for worker in (i1, i2, i3):
        async with UnitOfWork(sessionmaker) as uow:
            await svc.express_interest(uow.session, worker_user_id=worker, job_id=job_id, now=now)

    # A fourth distinct activation joins the same window and schedules the one
    # durable summary for the employer instead of a fourth individual alert.
    async with UnitOfWork(sessionmaker) as uow:
        await svc.express_interest(uow.session, worker_user_id=i4, job_id=job_id, now=now)
    async with UnitOfWork(sessionmaker) as uow:
        summary_actions = list(
            (
                await uow.session.execute(
                    select(ScheduledAction).where(
                        ScheduledAction.action_type == "INTEREST_BATCH_SUMMARY"
                    )
                )
            ).scalars()
        )
    assert len(summary_actions) == 1, "exactly one summary action per window"
    summary_deadline = summary_actions[0].run_at
    assert summary_deadline == now + dt.timedelta(seconds=600)

    # The registered handler executes at the window end and publishes the
    # summary intent; it must not fire early.
    from app.core.clock import FrozenClock

    early = FrozenClock(summary_deadline - dt.timedelta(seconds=1))
    async with UnitOfWork(sessionmaker) as uow:
        claimed_early = await scheduler_repository.claim_due(
            uow.session, now=early.now(), limit=50, max_attempts=5, lease_seconds=60
        )
    assert all(row.action_type != "INTEREST_BATCH_SUMMARY" for row in claimed_early), (
        "the summary must not be claimable before the window end"
    )

    clock.set(summary_deadline)
    await claim_and_run(
        sessionmaker,
        clock,
        action_type="INTEREST_BATCH_SUMMARY",
        entity_id=summary_actions[0].entity_id,
        settings=_Stub(),
    )

    # Distinct languages so all three templates render for real.
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text("UPDATE users SET language = 'hi' WHERE id = :u"),
            {"u": str(actual_blast_workers[0])},
        )
        await uow.session.execute(
            text("UPDATE users SET language = 'or' WHERE id = :u"), {"u": str(employer_id)}
        )

    async with UnitOfWork(sessionmaker) as uow:
        outbox = list(
            (
                await uow.session.execute(
                    text(
                        "SELECT event_type, event_key, payload::text FROM outbox_events "
                        "ORDER BY event_type, event_key"
                    )
                )
            ).all()
        )
    types = [row[0] for row in outbox]
    assert EVENT_MATCH_BLAST in types
    assert EVENT_INTEREST_RECEIVED in types

    publisher = OutboxPublisher(sessionmaker, settings, clock, _FakeRedis())  # type: ignore[arg-type]
    first = await publisher.run_once()
    assert first["failed"] == 0

    async with UnitOfWork(sessionmaker) as uow:
        notifications = list(
            (await uow.session.execute(select(Notification).order_by(Notification.created_at)))
            .scalars()
            .all()
        )
        deliveries = (
            await uow.session.execute(
                text(
                    "SELECT channel, status, provider_message_id, provider_name, outcome, "
                    "delivered_at FROM notification_deliveries"
                )
            )
        ).all()

    by_type: dict[str, list[Any]] = {}
    for n in notifications:
        by_type.setdefault(n.notification_type, []).append(n)

    # Worker recipients receive the job opportunity; the employer receives the
    # three individual alerts and exactly one window summary (the 4th worker).
    assert set(by_type) == {
        "match_blast_new_job",
        "interest_received",
        "interest_batch_summary",
    }
    assert len(by_type["interest_received"]) == 3
    summaries = by_type["interest_batch_summary"]
    assert len(summaries) == 1
    assert summaries[0].user_id == employer_id
    # The count is rendered into the localized body ("1 more worker ..."),
    # matching the existing catalogue convention of typed render params and an
    # empty persisted ``params``.
    assert "1" in summaries[0].rendered_body
    assert summaries[0].rendered_title and summaries[0].rendered_body
    for n in by_type["match_blast_new_job"]:
        assert n.user_id in actual_blast_workers
        assert n.rendered_title and n.rendered_body
    # The employer receives the interest alerts (never the workers).
    for n in by_type["interest_received"]:
        assert n.user_id == employer_id
        assert n.rendered_title and n.rendered_body
    assert by_type["interest_received"][0].language == "or"

    # Distinct logical notifications, not duplicates.
    dedupe = [n.dedupe_key for n in notifications]
    assert len(dedupe) == len(set(dedupe))

    # Replay must not duplicate.
    again = await publisher.run_once()
    assert again["processed"] == 0
    async with UnitOfWork(sessionmaker) as uow:
        count_after = (
            await uow.session.execute(text("SELECT count(*) FROM notifications"))
        ).scalar_one()
    assert count_after == len(notifications)

    # No fabricated external delivery; in-app lands legitimately.
    assert deliveries
    for channel, status, provider_message_id, provider_name, outcome, delivered_at in deliveries:
        assert provider_message_id is None and provider_name is None
        if channel == "in_app":
            assert status == "delivered" and outcome == "confirmed" and delivered_at is not None
        else:
            assert status == "queued" and outcome is None and delivered_at is None

    # No unsupported job.created event and no private contact leakage.
    assert "job.created" not in types
    for event_type, _key, payload in outbox:
        assert "@" not in payload or event_type in {EVENT_MATCH_BLAST, EVENT_INTEREST_RECEIVED}
        assert "phone" not in payload.lower()
        assert "address" not in payload.lower()
