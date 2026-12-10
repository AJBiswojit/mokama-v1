"""Role- and state-aware job visibility (Prompt 10 acceptance criterion 5).

Every assertion here is made against the real HTTP response, not against the
masking helper, so a bug in the projection and a bug in the route can never
cancel each other out. The privacy claim is stated negatively as well as
positively: no response of any kind may carry the exact address, a pincode, a
phone number or a moderation field to a non-owner.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.config import Settings
from app.core.uow import UnitOfWork
from sqlalchemy import text

from tests.integration.jobs_support import (
    add_auth_session,
    app_settings,
    client_for,
    headers,
    job_body,
    make_employer,
    make_worker,
    reference_data,
)

pytestmark = pytest.mark.integration

CREATE = "/api/v1/jobs"

#: Keys that must never reach a non-owner, in any state.
FORBIDDEN_FOR_NON_OWNER = (
    "address_text",
    "pincode",
    "employer_id",
    "employer_profile_id",
    "is_hidden",
    "version",
    "cancelled_by",
    "cancel_reason",
    "last_activity_at",
    "visibility_expires_at",
    "phone",
    "phone_e164",
    "contact_phone",
)


def _assert_no_private_keys(payload: dict[str, Any], *, who: str) -> None:
    for key in FORBIDDEN_FOR_NON_OWNER:
        assert key not in payload, f"{who} response leaked {key}: {payload}"
    area = payload["area"]
    assert area["precision"] == "block"
    assert set(area) == {
        "block_id",
        "district_id",
        "state_id",
        "block_name",
        "district_name",
        "state_name",
        "precision",
    }, area


async def test_open_job_owner_worker_and_outsider_visibility(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """OPEN: the owner sees everything of theirs, a worker sees block-level only."""
    await __import__("app.modules.reference.seed", fromlist=["run_seed"]).run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    owner, owner_session = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker_session = uuid.uuid4()
    await add_auth_session(sessionmaker, worker, worker_session, frozen_clock.now())
    stranger = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)

    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE,
            json=job_body(refs),
            headers={
                **headers(settings, owner, owner_session, frozen_clock),
                "Idempotency-Key": "mask-create-1",
            },
        )
        assert created.status_code == 201, created.text
        job_id = created.json()["job"]["id"]
        owner_view = created.json()["job"]

        worker_response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers=headers(settings, worker, worker_session, frozen_clock),
        )
        stranger_response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers=headers(settings, stranger[0], stranger[1], frozen_clock),
        )

    # The owner's own record is complete: it is their data, not a disclosure.
    assert owner_view["address_text"] == "Plot 14, near Balakati bus stop"
    assert owner_view["pincode"] == "752100"
    assert owner_view["employer_id"] == str(owner)

    assert worker_response.status_code == 200, worker_response.text
    worker_view = worker_response.json()
    _assert_no_private_keys(worker_view, who="worker")
    # The advertised terms a worker must be able to judge are present.
    assert worker_view["title"] == owner_view["title"]
    assert worker_view["trade_id"] == owner_view["trade_id"]
    assert worker_view["wage_per_day_paise"] == 60000
    assert worker_view["start_date"] == owner_view["start_date"]
    assert worker_view["status"] == "OPEN"

    # A different employer is not a participant: the job does not exist for them.
    assert stranger_response.status_code == 404


async def test_hidden_job_is_owner_only(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """Moderation's ``is_hidden`` flag removes a job from every non-owner reader."""
    await __import__("app.modules.reference.seed", fromlist=["run_seed"]).run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    owner, owner_session = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker_session = uuid.uuid4()
    await add_auth_session(sessionmaker, worker, worker_session, frozen_clock.now())

    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE,
            json=job_body(refs),
            headers={
                **headers(settings, owner, owner_session, frozen_clock),
                "Idempotency-Key": "hidden-create-1",
            },
        )
        job_id = created.json()["job"]["id"]

    # Moderation owns the flag (Prompt 18 exposes the endpoint); the operator
    # path is simulated here because Prompt 10 must already respect it.
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text("UPDATE jobs SET is_hidden = true WHERE id = :id"), {"id": job_id}
        )

    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        worker_response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers=headers(settings, worker, worker_session, frozen_clock),
        )
        owner_response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers=headers(settings, owner, owner_session, frozen_clock),
        )

    assert worker_response.status_code == 404
    assert owner_response.status_code == 200
    assert owner_response.json()["is_hidden"] is True


async def test_assigned_worker_is_recognized_from_the_assignment_row(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """Booked-party status is derived from the assignment, never from the status string.

    The synthetic assignment exists only to prove the *visibility* rule: Prompt 10
    creates no booking, and this test does not claim a live booking flow exists.
    """
    await __import__("app.modules.reference.seed", fromlist=["run_seed"]).run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    owner, owner_session = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    assigned = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    other_worker = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    assigned_session, other_session = uuid.uuid4(), uuid.uuid4()
    await add_auth_session(sessionmaker, assigned, assigned_session, frozen_clock.now())
    await add_auth_session(sessionmaker, other_worker, other_session, frozen_clock.now())

    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE,
            json=job_body(refs),
            headers={
                **headers(settings, owner, owner_session, frozen_clock),
                "Idempotency-Key": "assigned-create-1",
            },
        )
        job_id = created.json()["job"]["id"]

    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text(
                "INSERT INTO booking_assignments (job_id, employer_id, worker_id, status, "
                "payment_mode, provider, terms_snapshot, accepted_at, booking_deadline) VALUES "
                "(:job, :employer, :worker, 'booked', 'RECORD_ONLY', NULL, '{}'::jsonb, "
                ":now, :deadline)"
            ),
            {
                "job": job_id,
                "employer": str(owner),
                "worker": str(assigned),
                "now": frozen_clock.now(),
                "deadline": frozen_clock.now() + dt.timedelta(hours=2),
            },
        )

    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        assigned_response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers=headers(settings, assigned, assigned_session, frozen_clock),
        )
        other_response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers=headers(settings, other_worker, other_session, frozen_clock),
        )

    assert assigned_response.status_code == 200
    _assert_no_private_keys(assigned_response.json(), who="assigned worker")
    # Once a job is held by a specific worker, an unrelated worker is not shown
    # it at all: an unavailable record and an unauthorized one are the same 404.
    assert other_response.status_code == 404


async def test_listing_returns_only_the_callers_own_jobs_newest_first(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await __import__("app.modules.reference.seed", fromlist=["run_seed"]).run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    owner, owner_session = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    other, other_session = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, owner, owner_session, frozen_clock)

    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        made = []
        for index in range(3):
            response = await client.post(
                CREATE,
                json=job_body(refs, title=f"Paged job number {index}"),
                headers={**auth, "Idempotency-Key": f"list-create-{index}"},
            )
            assert response.status_code == 201, response.text
            made.append(response.json()["job"]["id"])
            frozen_clock.advance(seconds=1)

        page_one = await client.get("/api/v1/me/jobs?limit=2", headers=auth)
        first_body = page_one.json()
        assert page_one.status_code == 200
        assert [item["id"] for item in first_body["items"]] == [made[2], made[1]]
        assert first_body["has_more"] is True
        assert first_body["next_cursor"]

        page_two = await client.get(
            f"/api/v1/me/jobs?limit=2&cursor={first_body['next_cursor']}", headers=auth
        )
        second_body = page_two.json()
        assert [item["id"] for item in second_body["items"]] == [made[0]]
        assert second_body["has_more"] is False

        # The cursor is bound to the caller: another employer cannot reuse it.
        stolen = await client.get(
            f"/api/v1/me/jobs?limit=2&cursor={first_body['next_cursor']}",
            headers=headers(settings, other, other_session, frozen_clock),
        )
        assert stolen.status_code in {400, 422}

        # The owner sees their own address in their own listing.
        assert first_body["items"][0]["address_text"] is not None


async def test_status_filter_and_invalid_cursor_are_handled(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await __import__("app.modules.reference.seed", fromlist=["run_seed"]).run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    owner, owner_session = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, owner, owner_session, frozen_clock)

    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE, json=job_body(refs), headers={**auth, "Idempotency-Key": "filter-create-1"}
        )
        job_id = created.json()["job"]["id"]
        await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "plans_changed"},
            headers={**auth, "Idempotency-Key": "filter-cancel-1"},
        )
        cancelled_page = await client.get("/api/v1/me/jobs?status=CANCELLED", headers=auth)
        open_page = await client.get("/api/v1/me/jobs?status=OPEN", headers=auth)
        garbage = await client.get("/api/v1/me/jobs?cursor=not-a-cursor", headers=auth)
        unknown_filter = await client.get("/api/v1/me/jobs?status=NOPE", headers=auth)

    assert [item["status"] for item in cancelled_page.json()["items"]] == ["CANCELLED"]
    assert open_page.json()["items"] == []
    assert garbage.status_code in {400, 422}
    assert unknown_filter.status_code == 422
