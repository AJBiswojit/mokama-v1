"""Prompt 12 HTTP contract, authorization, privacy and idempotency.

Every request goes through the real ASGI application, the real access tokens, the
real role guards, the real durable-idempotency middleware and the real database.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.core.config import PaymentMode, Settings
from app.core.uow import UnitOfWork
from app.db.models.jobs import Job, JobRequest
from app.db.models.trust_ops import OutboxEvent, ScheduledAction
from app.modules.reference.seed import run_seed
from sqlalchemy import select

from tests.integration.jobs_support import (
    app_settings,
    client_for,
    create_app,
    headers,
    job_body,
)
from tests.integration.requests_support import make_employer, make_worker, reference_data

pytestmark = pytest.mark.integration

CREATE = "/api/v1/jobs/{job_id}/requests"
ACCEPT = "/api/v1/requests/{request_id}/accept"
REJECT = "/api/v1/requests/{request_id}/reject"
WITHDRAW = "/api/v1/jobs/{job_id}/requests/{request_id}/withdraw"
MY_REQUESTS = "/api/v1/me/requests"


def record_only(settings: Settings) -> Settings:
    """The deployment mode Prompt 12 can honestly support end to end.

    ``RECORD_ONLY`` bookings are confirmed by agreement alone; ESCROW needs the
    funding lifecycle from Prompt 14 and must fail closed until then, so the
    suite declares the mode it exercises rather than silently inheriting MOCK.
    """
    return settings.model_copy(update={"payment_mode": PaymentMode.RECORD_ONLY})


async def _job(
    sessionmaker: Any,
    settings: Settings,
    clock: Any,
    refs: dict[str, uuid.UUID],
    employer: uuid.UUID,
    employer_session: uuid.UUID,
    **overrides: Any,
) -> uuid.UUID:
    """Publish a listing over HTTP so the test sees exactly what an employer sees."""
    app_ = create_app(settings, clock=clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        response = await client.post(
            "/api/v1/jobs",
            json=job_body(refs, **overrides),
            headers={
                **headers(settings, employer, employer_session, clock),
                "Idempotency-Key": f"job-{uuid.uuid4()}",
            },
        )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["job"]["id"])


async def _send(
    sessionmaker: Any,
    settings: Settings,
    clock: Any,
    *,
    employer: uuid.UUID,
    employer_session: uuid.UUID,
    job_id: uuid.UUID,
    worker: uuid.UUID,
    key: str | None = None,
) -> Any:
    app_ = create_app(settings, clock=clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        return await client.post(
            CREATE.format(job_id=job_id),
            json={"worker_id": str(worker), "source": "employer_search"},
            headers={
                **headers(settings, employer, employer_session, clock),
                "Idempotency-Key": key or f"request-{uuid.uuid4()}",
            },
        )


# ---------------------------------------------------------------------------
# Contract shape
# ---------------------------------------------------------------------------


async def test_full_negotiation_round_trip(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """Employer offers, worker accepts, both sides see the commitment."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, worker_session = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)

    created = await _send(
        sessionmaker,
        settings,
        frozen_clock,
        employer=employer,
        employer_session=employer_session,
        job_id=job_id,
        worker=worker,
    )
    assert created.status_code == 201, created.text
    payload = created.json()["request"]
    assert payload["status"] == "PENDING"
    assert payload["payment_mode"] == "RECORD_ONLY"
    assert payload["worker_id"] == str(worker)
    assert payload["direction"] == "outgoing"
    assert payload["expires_at"]

    app_ = create_app(settings, clock=frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        accepted = await client.post(
            ACCEPT.format(request_id=payload["id"]),
            headers={
                **headers(settings, worker, worker_session, frozen_clock),
                "Idempotency-Key": f"accept-{uuid.uuid4()}",
            },
        )
        assert accepted.status_code == 200, accepted.text
        body = accepted.json()
        assert body["request"]["status"] == "ACCEPTED"
        assert body["request"]["direction"] == "incoming"
        assert body["assignment"]["status"] == "booked"
        assert body["assignment"]["payment_mode"] == "RECORD_ONLY"
        # Before the commitment existed the contact key was absent; now that the
        # participant stage is reached, each side may see the other's number.
        reveal = await client.get(
            f"{MY_REQUESTS}?role=worker",
            headers=headers(settings, worker, worker_session, frozen_clock),
        )
        assert reveal.json()["items"][0]["contact_phone"].startswith("+91")
        assert reveal.json()["items"][0]["contact_reveal_for"] == "employer"

        listing = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers=headers(settings, employer, employer_session, frozen_clock),
        )
        assert listing.status_code == 200, listing.text
        assert listing.json()["status"] == "BOOKED"


async def test_me_requests_lists_both_sides_with_cursor_paging(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, worker_session = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_ids = [
        await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)
        for _ in range(2)
    ]
    for job_id in job_ids:
        response = await _send(
            sessionmaker,
            settings,
            frozen_clock,
            employer=employer,
            employer_session=employer_session,
            job_id=job_id,
            worker=worker,
        )
        assert response.status_code == 201, response.text

    app_ = create_app(settings, clock=frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        worker_view = await client.get(
            f"{MY_REQUESTS}?role=worker&limit=1",
            headers=headers(settings, worker, worker_session, frozen_clock),
        )
        employer_view = await client.get(
            f"{MY_REQUESTS}?role=employer",
            headers=headers(settings, employer, employer_session, frozen_clock),
        )
    assert worker_view.status_code == 200, worker_view.text
    page = worker_view.json()
    assert len(page["items"]) == 1
    assert page["next_cursor"]
    assert employer_view.status_code == 200, employer_view.text
    assert len(employer_view.json()["items"]) == 2


async def test_unauthenticated_and_wrong_role_are_refused(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, worker_session = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)

    app_ = create_app(settings, clock=frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        anonymous = await client.post(
            CREATE.format(job_id=job_id),
            json={"worker_id": str(worker)},
            headers={"Idempotency-Key": "anon-request-1"},
        )
        worker_attempt = await client.post(
            CREATE.format(job_id=job_id),
            json={"worker_id": str(worker)},
            headers={
                **headers(settings, worker, worker_session, frozen_clock),
                "Idempotency-Key": "worker-request-1",
            },
        )
        employer_listing = await client.get(
            f"{MY_REQUESTS}?role=worker",
            headers=headers(settings, employer, employer_session, frozen_clock),
        )
    assert anonymous.status_code == 401
    assert worker_attempt.status_code == 403
    assert worker_attempt.json()["error"]["code"] == "FORBIDDEN"
    assert employer_listing.status_code == 403


async def test_missing_idempotency_key_is_a_contract_violation(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)
    app_ = create_app(settings, clock=frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        response = await client.post(
            CREATE.format(job_id=job_id),
            json={"worker_id": str(worker)},
            headers=headers(settings, employer, employer_session, frozen_clock),
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BAD_REQUEST"
    assert "Idempotency-Key" in response.json()["error"]["message"]


async def test_replay_of_the_same_idempotency_key_returns_one_request(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)
    key = f"replay-{uuid.uuid4()}"
    first = await _send(
        sessionmaker,
        settings,
        frozen_clock,
        employer=employer,
        employer_session=employer_session,
        job_id=job_id,
        worker=worker,
        key=key,
    )
    second = await _send(
        sessionmaker,
        settings,
        frozen_clock,
        employer=employer,
        employer_session=employer_session,
        job_id=job_id,
        worker=worker,
        key=key,
    )
    assert first.status_code == 201
    assert second.status_code in {200, 201}
    assert first.json()["request"]["id"] == second.json()["request"]["id"]
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(select(JobRequest).where(JobRequest.job_id == job_id))
            ).scalars()
        )
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# Privacy and authorization on the wire
# ---------------------------------------------------------------------------


async def test_contact_details_are_withheld_before_a_commitment_exists(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """An outstanding offer is not a relationship: no phone number flows."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, worker_session = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)
    created = await _send(
        sessionmaker,
        settings,
        frozen_clock,
        employer=employer,
        employer_session=employer_session,
        job_id=job_id,
        worker=worker,
    )
    request_id = created.json()["request"]["id"]

    app_ = create_app(settings, clock=frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        as_worker = await client.get(
            f"{MY_REQUESTS}?role=worker",
            headers=headers(settings, worker, worker_session, frozen_clock),
        )
        as_employer = await client.get(
            f"{MY_REQUESTS}?role=employer",
            headers=headers(settings, employer, employer_session, frozen_clock),
        )
    assert as_worker.status_code == 200, as_worker.text
    assert as_employer.status_code == 200, as_employer.text
    for payload in (as_worker.json()["items"], as_employer.json()["items"]):
        item = payload[0]
        assert item["id"] == request_id
        assert item["assignment"] is None
        assert "contact_phone" not in item  # the key is absent, not blank
        assert "contact_reveal_for" not in item


async def test_employer_cannot_withdraw_another_employers_intent(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    owner, owner_session = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    other, other_session = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, owner, owner_session)
    created = await _send(
        sessionmaker,
        settings,
        frozen_clock,
        employer=owner,
        employer_session=owner_session,
        job_id=job_id,
        worker=worker,
    )
    request_id = created.json()["request"]["id"]

    app_ = create_app(settings, clock=frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        attempt = await client.post(
            WITHDRAW.format(job_id=job_id, request_id=request_id),
            headers={
                **headers(settings, other, other_session, frozen_clock),
                "Idempotency-Key": f"withdraw-{uuid.uuid4()}",
            },
        )
    assert attempt.status_code in {403, 404}, attempt.text
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.execute(
                select(JobRequest).where(JobRequest.id == uuid.UUID(request_id))
            )
        ).scalar_one()
    assert row.status == "PENDING"


async def test_withdraw_reopens_the_listing(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)
    created = await _send(
        sessionmaker,
        settings,
        frozen_clock,
        employer=employer,
        employer_session=employer_session,
        job_id=job_id,
        worker=worker,
    )
    request_id = created.json()["request"]["id"]
    app_ = create_app(settings, clock=frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        response = await client.post(
            WITHDRAW.format(job_id=job_id, request_id=request_id),
            headers={
                **headers(settings, employer, employer_session, frozen_clock),
                "Idempotency-Key": f"withdraw-{uuid.uuid4()}",
            },
        )
        assert response.status_code == 200, response.text
        listing = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers=headers(settings, employer, employer_session, frozen_clock),
        )
    assert response.json()["request"]["status"] == "WITHDRAWN"
    assert listing.json()["status"] == "OPEN"


async def test_job_cancellation_atomically_withdraws_the_pending_offer(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)
    created = await _send(
        sessionmaker,
        settings,
        frozen_clock,
        employer=employer,
        employer_session=employer_session,
        job_id=job_id,
        worker=worker,
    )
    request_id = created.json()["request"]["id"]

    app_ = create_app(settings, clock=frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        response = await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "plans_changed", "note": "Work postponed"},
            headers={
                **headers(settings, employer, employer_session, frozen_clock),
                "Idempotency-Key": f"cancel-{uuid.uuid4()}",
            },
        )
    assert response.status_code == 200, response.text
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(
                select(JobRequest).where(JobRequest.id == uuid.UUID(request_id))
            )
        ).scalar_one()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        action = (
            await uow.session.execute(
                select(ScheduledAction).where(ScheduledAction.entity_id == uuid.UUID(request_id))
            )
        ).scalar_one()
        withdrawn = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(
                        OutboxEvent.event_key == f"request.withdrawn:{request_id}"
                    )
                )
            ).scalars()
        )
    assert request.status == "WITHDRAWN"
    assert job.status == "CANCELLED"
    assert action.status == "cancelled"
    assert withdrawn, "the worker must be told their offer is gone"


async def test_accepting_a_cancelled_listing_fails_cleanly(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, worker_session = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)
    created = await _send(
        sessionmaker,
        settings,
        frozen_clock,
        employer=employer,
        employer_session=employer_session,
        job_id=job_id,
        worker=worker,
    )
    request_id = created.json()["request"]["id"]
    app_ = create_app(settings, clock=frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "plans_changed"},
            headers={
                **headers(settings, employer, employer_session, frozen_clock),
                "Idempotency-Key": f"cancel-{uuid.uuid4()}",
            },
        )
        refusal = await client.post(
            ACCEPT.format(request_id=request_id),
            headers={
                **headers(settings, worker, worker_session, frozen_clock),
                "Idempotency-Key": f"accept-{uuid.uuid4()}",
            },
        )
    # The offer is withdrawn in the same transaction as the cancellation, so the
    # authoritative answer is "this is no longer actionable" - not a booking.
    assert refusal.status_code in {404, 409, 422}, refusal.text
    assert refusal.json()["error"]["code"] in {
        "NOT_FOUND",
        "CONFLICT",
        "INVALID_STATE_TRANSITION",
    }


async def test_offering_to_an_ineligible_worker_explains_nothing_private(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, _ = await make_worker(
        sessionmaker, now=frozen_clock.now(), refs=refs, is_available=False
    )
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)
    response = await _send(
        sessionmaker,
        settings,
        frozen_clock,
        employer=employer,
        employer_session=employer_session,
        job_id=job_id,
        worker=worker,
    )
    assert response.status_code in {403, 409, 422}, response.text
    error = response.json()["error"]
    assert "phone" not in str(error).lower()


async def test_worker_only_account_cannot_use_employer_withdraw(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = record_only(app_settings(test_settings))
    employer, employer_session = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs
    )
    worker, worker_session = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id = await _job(sessionmaker, settings, frozen_clock, refs, employer, employer_session)
    created = await _send(
        sessionmaker,
        settings,
        frozen_clock,
        employer=employer,
        employer_session=employer_session,
        job_id=job_id,
        worker=worker,
    )
    request_id = created.json()["request"]["id"]
    app_ = create_app(settings, clock=frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        response = await client.post(
            WITHDRAW.format(job_id=job_id, request_id=request_id),
            headers={
                **headers(settings, worker, worker_session, frozen_clock),
                "Idempotency-Key": f"withdraw-{uuid.uuid4()}",
            },
        )
    assert response.status_code == 403
