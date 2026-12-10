"""Prompt 10 job lifecycle over the real API, real PostgreSQL and real tokens.

Covers authorization, validation, the four approved transitions, editing,
cancellation safety, durable identity, counters and privacy masking.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.db.models.identity import EmployerProfile, UserRoleAssignment
from app.db.models.jobs import Job, JobStatusEvent
from app.db.models.trust_ops import ScheduledAction
from app.modules.jobs.service import (
    expiry_deadline,
    idle_deadline,
    start_date_deadline,
)
from app.modules.reference.seed import run_seed
from sqlalchemy import select, text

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

#: Stand-in for a NULL activity timestamp in comparisons only.
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


async def _job_row(sessions: Any, job_id: str) -> Job:
    async with UnitOfWork(sessions) as uow:
        row: Job = (
            await uow.session.execute(select(Job).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one()
    return row


async def _events(sessions: Any, job_id: str) -> list[JobStatusEvent]:
    async with UnitOfWork(sessions) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(JobStatusEvent)
                    .where(JobStatusEvent.job_id == uuid.UUID(job_id))
                    .order_by(JobStatusEvent.created_at, JobStatusEvent.id)
                )
            ).scalars()
        )
    return rows


async def _actions(
    sessions: Any, job_id: str, action_type: str = "JOB_EXPIRE"
) -> list[ScheduledAction]:
    async with UnitOfWork(sessions) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(ScheduledAction)
                    .where(
                        ScheduledAction.entity_id == uuid.UUID(job_id),
                        ScheduledAction.action_type == action_type,
                    )
                    .order_by(ScheduledAction.generation)
                )
            ).scalars()
        )
    return rows


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------


async def test_creation_requires_authentication_and_employer_role(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    worker = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    wsess = uuid.uuid4()
    await add_auth_session(sessionmaker, worker, wsess, frozen_clock.now())
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        anonymous = await client.post(CREATE, json=job_body(refs))
        assert anonymous.status_code == 401

        worker_attempt = await client.post(
            CREATE,
            json=job_body(refs),
            headers={
                **headers(settings, worker, wsess, frozen_clock),
                "Idempotency-Key": "worker-create-attempt-1",
            },
        )
        # A worker-only account has no active employer role: refused, and the
        # reason does not disclose anything about the employer surface.
        assert worker_attempt.status_code == 403
        assert worker_attempt.json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.parametrize(
    ("kwargs", "expected_reason"),
    [
        ({"role_status": "under_review"}, "employer_role_not_active"),
        ({"complete_profile": False}, "employer_profile_incomplete"),
        ({"adult": "unknown"}, "adult_eligibility_required"),
        ({"consents": False}, "consent_required"),
        ({"status": "suspended"}, "account_unavailable"),
        ({"status": "deleted"}, "account_unavailable"),
    ],
)
async def test_employer_eligibility_matrix(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: Any,
    kwargs: dict[str, Any],
    expected_reason: str,
) -> None:
    """Every eligibility prerequisite is independently required."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs, **kwargs)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        response = await client.post(
            CREATE,
            json=job_body(refs),
            headers={
                **headers(settings, user, sess, frozen_clock),
                "Idempotency-Key": f"eligibility-{expected_reason}",
            },
        )
    assert response.status_code in {401, 403}, response.text
    # A suspended/deleted account cannot even authenticate; others are 403.
    if response.status_code == 403:
        assert response.json()["error"]["details"]["reason"] == expected_reason


async def test_dual_role_account_still_needs_active_employer_role(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(
        sessionmaker, now=frozen_clock.now(), refs=refs, role_status="under_review"
    )
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(UserRoleAssignment(user_id=user, role="worker", role_status="active"))
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        response = await client.post(
            CREATE,
            json=job_body(refs),
            headers={
                **headers(settings, user, sess, frozen_clock),
                "Idempotency-Key": "dual-role-employer-pending",
            },
        )
    assert response.status_code == 403
    assert response.json()["error"]["details"]["reason"] == "employer_role_not_active"


async def test_cross_owner_detail_edit_and_cancel_are_indistinguishable_from_missing(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    owner, owner_sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    other, other_sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    owner_headers = {
        **headers(settings, owner, owner_sess, frozen_clock),
        "Idempotency-Key": "owner-create-1",
    }
    other_headers = {
        **headers(settings, other, other_sess, frozen_clock),
        "Idempotency-Key": "other-edit-1",
    }
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(CREATE, json=job_body(refs), headers=owner_headers)
        assert created.status_code == 201, created.text
        job_id = created.json()["job"]["id"]
        missing = str(uuid.uuid4())

        for path in (f"/api/v1/jobs/{job_id}", f"/api/v1/jobs/{missing}"):
            response = await client.get(path, headers=other_headers)
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "NOT_FOUND"

        edit = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "title": "Hijacked job title"},
            headers={**other_headers, "Idempotency-Key": "other-edit-2"},
        )
        assert edit.status_code == 404

        cancel = await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "plans_changed"},
            headers={**other_headers, "Idempotency-Key": "other-cancel-1"},
        )
        assert cancel.status_code == 404

        listing = await client.get("/api/v1/me/jobs", headers=other_headers)
        assert listing.status_code == 200
        assert listing.json()["items"] == []


async def test_authority_lost_mid_flight_blocks_the_mutation(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """A committed suspension is re-read inside the mutation transaction."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    user_headers = {
        **headers(settings, user, sess, frozen_clock),
        "Idempotency-Key": "race-authority-1",
    }
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        first = await client.post(CREATE, json=job_body(refs), headers=user_headers)
        assert first.status_code == 201, first.text
        async with UnitOfWork(sessionmaker) as uow:
            role = (
                await uow.session.execute(
                    select(UserRoleAssignment).where(
                        UserRoleAssignment.user_id == user,
                        UserRoleAssignment.role == "employer",
                    )
                )
            ).scalar_one()
            role.role_status = "suspended"
        second = await client.post(
            CREATE,
            json=job_body(refs),
            headers={
                **headers(settings, user, sess, frozen_clock),
                "Idempotency-Key": "race-authority-2",
            },
        )
    assert second.status_code == 403
    assert second.json()["error"]["details"]["reason"] == "employer_role_not_active"
    # The already-created job is untouched and keeps its single creation event.
    assert len(await _events(sessionmaker, first.json()["job"]["id"])) == 1


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"title": "abcd"}, None),  # schema-level, 422 from Pydantic
        ({"wage_per_day_paise": 0}, None),
        ({"wage_per_day_paise": 1_500_001}, "wage_exceeds_sanity_cap"),
        # The frozen clock is 2026-01-01, so this date is genuinely past.
        ({"start_date": "2025-12-01", "end_date": "2025-12-02"}, "date_in_past"),
        # Unordered dates are rejected by the request schema before any service
        # rule runs, so the envelope carries no service ``reason``.
        ({"end_date": "2026-12-19"}, None),
        ({"end_date": "2027-03-01"}, "job_span_exceeds_maximum"),
        ({"shift_end_time": "09:00:00"}, None),  # schema rejects the overnight shift
        ({"start_time": "18:00:00", "shift_end_time": "02:00:00"}, None),
    ],
)
async def test_validation_rejects_invalid_terms(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: Any,
    overrides: dict[str, Any],
    reason: str | None,
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        response = await client.post(
            CREATE,
            json=job_body(refs, **overrides),
            headers={
                **headers(settings, user, sess, frozen_clock),
                "Idempotency-Key": f"invalid-{uuid.uuid4()}",
            },
        )
    assert response.status_code == 422, response.text
    if reason is not None:
        assert response.json()["error"]["details"]["reason"] == reason


async def test_validation_rejects_inactive_reference_data_and_broken_hierarchy(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    other = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)

    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text("UPDATE trades SET is_active = false WHERE id = :id"), {"id": refs["trade"]}
        )
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        inactive_trade = await client.post(
            CREATE,
            json=job_body(refs),
            headers={**auth, "Idempotency-Key": "inactive-trade-1"},
        )
        assert inactive_trade.status_code == 422
        assert inactive_trade.json()["error"]["details"]["reason"] == "inactive_or_unknown_trade"
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text("UPDATE trades SET is_active = true WHERE id = :id"), {"id": refs["trade"]}
        )
    # District from a different state, block from a different district.
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        crossed = await client.post(
            CREATE,
            json=job_body(refs, district_id=str(other["district"])),
            headers={**auth, "Idempotency-Key": "crossed-hierarchy-1"},
        )
        assert crossed.status_code == 422
        assert crossed.json()["error"]["details"]["reason"] == "invalid_location_chain"
        crossed_block = await client.post(
            CREATE,
            json=job_body(refs, block_id=str(other["block"])),
            headers={**auth, "Idempotency-Key": "crossed-block-1"},
        )
        assert crossed_block.status_code == 422


async def test_hourly_terms_are_exact_and_bounded(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        # 8-hour shift => 9 hours of payable time does not fit the day.
        too_long = await client.post(
            CREATE,
            json=job_body(refs, job_type="per_hour", max_hours="9.0"),
            headers={**auth, "Idempotency-Key": "hourly-too-long-1"},
        )
        assert too_long.status_code == 422
        assert too_long.json()["error"]["details"]["reason"] == "max_hours_exceeds_shift"

        # 200000 paise/hour x 8h = 1,600,000 > 1,500,000 daily sanity cap, with
        # no rounding: the exact product decides.
        over_cap = await client.post(
            CREATE,
            json=job_body(
                refs,
                job_type="per_hour",
                rate_per_hour_paise=200000,
                max_hours="8.0",
            ),
            headers={**auth, "Idempotency-Key": "hourly-over-cap-1"},
        )
        assert over_cap.status_code == 422
        assert over_cap.json()["error"]["details"]["reason"] == "hourly_wage_exceeds_sanity_cap"

        # Exactly at the cap is accepted (no silent reduction).
        at_cap = await client.post(
            CREATE,
            json=job_body(
                refs,
                job_type="per_hour",
                rate_per_hour_paise=187500,
                max_hours="8.0",
            ),
            headers={**auth, "Idempotency-Key": "hourly-at-cap-1"},
        )
        assert at_cap.status_code == 201, at_cap.text
        assert at_cap.json()["job"]["rate_per_hour_paise"] == 187500
        assert at_cap.json()["job"]["max_hours"] == "8.0"

        # Contradictory hourly + daily terms are rejected by the schema.
        mixed = await client.post(
            CREATE,
            json=job_body(refs, job_type="per_hour", wage_per_day_paise=50000),
            headers={**auth, "Idempotency-Key": "hourly-mixed-1"},
        )
        assert mixed.status_code == 422


async def test_client_cannot_supply_identity_status_or_ownership_fields(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        for override in (
            {"status": "BOOKED"},
            {"employer_id": str(uuid.uuid4())},
            {"employer_profile_id": str(uuid.uuid4())},
            {"code": "JOB-2026-999999"},
            {"is_hidden": True},
            {"version": 99},
        ):
            response = await client.post(
                CREATE,
                json=job_body(refs, **override),
                headers={**auth, "Idempotency-Key": f"override-{uuid.uuid4()}"},
            )
            assert response.status_code == 422, override
        created = await client.post(
            CREATE,
            json=job_body(refs),
            headers={**auth, "Idempotency-Key": "override-control-1"},
        )
    assert created.status_code == 201, created.text
    job = created.json()["job"]
    assert job["status"] == "OPEN"
    assert job["is_hidden"] is False
    assert job["version"] == 1
    assert job["employer_id"] == str(user)


# ---------------------------------------------------------------------------
# Creation effects: code, history, counter, mandatory action
# ---------------------------------------------------------------------------


async def test_creation_allocates_durable_code_history_counter_and_expiry(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        first = await client.post(
            CREATE, json=job_body(refs), headers={**auth, "Idempotency-Key": "durable-1"}
        )
        second = await client.post(
            CREATE, json=job_body(refs), headers={**auth, "Idempotency-Key": "durable-2"}
        )
    assert first.status_code == 201 and second.status_code == 201
    code_one = first.json()["job"]["code"]
    code_two = second.json()["job"]["code"]
    assert code_one.startswith("JOB-2026-")
    assert len(code_one.split("-")[2]) == 6
    assert code_one != code_two

    events = await _events(sessionmaker, first.json()["job"]["id"])
    assert len(events) == 1
    event = events[0]
    assert (event.from_status, event.to_status) == (None, "OPEN")
    assert event.actor_type == "employer" and event.actor_id == user
    assert event.occurrence_key == f"job:{first.json()['job']['id']}:create:v1"
    assert "address_text" not in (event.meta or {})

    actions = await _actions(sessionmaker, first.json()["job"]["id"])
    assert len(actions) == 1
    action = actions[0]
    job = await _job_row(sessionmaker, first.json()["job"]["id"])
    expected = expiry_deadline(
        start_date=job.start_date,
        created_at=job.created_at,
        last_activity_at=job.last_activity_at,
        idle_days=30,
    )
    assert action.run_at == expected
    assert action.original_run_at == expected
    assert action.status == "pending"
    assert action.entity_type == "job"
    assert action.logical_key == f"JOB_EXPIRE:job:{job.id}:v1"
    payload: dict[str, Any] = action.payload or {}
    assert payload["start_date"] == "2026-12-20"
    assert payload["deadline"] == expected.isoformat()

    async with UnitOfWork(sessionmaker) as uow:
        profile = (
            await uow.session.execute(
                select(EmployerProfile).where(EmployerProfile.user_id == user)
            )
        ).scalar_one()
        assert profile.jobs_posted == 2
        # Posting a job never moves the Honour Score.
        assert profile.honour_score == 50


async def test_expiry_deadline_is_exact_next_local_midnight(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """The start-date deadline is the following local midnight, not 23:59:59."""
    assert start_date_deadline(dt.date(2026, 12, 20)) == dt.datetime(
        2026, 12, 20, 18, 30, tzinfo=dt.UTC
    )
    # 2026-12-20T18:30Z == 2026-12-21T00:00+05:30: the working day is over.
    anchor = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.UTC)
    assert idle_deadline(created_at=anchor, last_activity_at=None, idle_days=30) == dt.datetime(
        2026, 12, 31, 12, 0, tzinfo=dt.UTC
    )
    # Earlier of the two decides which bound applies.
    assert expiry_deadline(
        start_date=dt.date(2027, 1, 5),
        created_at=anchor,
        last_activity_at=None,
        idle_days=30,
    ) == dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.UTC)
    assert expiry_deadline(
        start_date=dt.date(2026, 12, 20),
        created_at=anchor,
        last_activity_at=None,
        idle_days=30,
    ) == dt.datetime(2026, 12, 20, 18, 30, tzinfo=dt.UTC)


# ---------------------------------------------------------------------------
# Editing
# ---------------------------------------------------------------------------


async def test_edit_allowlist_versioning_and_no_op_behaviour(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE, json=job_body(refs), headers={**auth, "Idempotency-Key": "edit-create-1"}
        )
        job_id = created.json()["job"]["id"]
        job_before = await _job_row(sessionmaker, job_id)

        # A no-op edit changes nothing: no version bump, no history, no action.
        noop = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "title": created.json()["job"]["title"]},
            headers={**auth, "Idempotency-Key": "edit-noop-1"},
        )
        assert noop.status_code == 200
        assert noop.json()["changed_fields"] == []
        assert len(await _events(sessionmaker, job_id)) == 1
        assert len(await _actions(sessionmaker, job_id)) == 1

        # A substantive edit bumps the version, writes one history row, refreshes
        # qualifying activity and supersedes the expiry generation.
        frozen_clock.advance(seconds=120)
        edited = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={
                "expected_version": 1,
                "title": "Boundary wall repair (revised)",
                "wage_per_day_paise": 65000,
            },
            headers={**auth, "Idempotency-Key": "edit-substantive-1"},
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["changed_fields"] == ["title", "wage_per_day_paise"]
        assert edited.json()["job"]["version"] == 2
        events = await _events(sessionmaker, job_id)
        assert len(events) == 2
        assert (events[1].from_status, events[1].to_status) == ("OPEN", "OPEN")
        assert events[1].occurrence_key == f"job:{job_id}:edit:v2"
        job_after = await _job_row(sessionmaker, job_id)
        assert (job_after.last_activity_at or _EPOCH) > (job_before.last_activity_at or _EPOCH)

        actions = await _actions(sessionmaker, job_id)
        assert len(actions) == 2
        assert actions[0].status == "cancelled"
        assert actions[0].superseded_by == actions[1].id
        assert actions[1].generation == 2

        # A stale expected_version is a conflict that carries the truth.
        stale = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "title": "Stale write attempt"},
            headers={**auth, "Idempotency-Key": "edit-stale-1"},
        )
        assert stale.status_code == 409
        details = stale.json()["error"]["details"]
        assert details["reason"] == "version_conflict"
        assert details["current_version"] == 2

        # Protected fields are not editable at all.
        for protected in (
            {"job_type": "per_hour"},
            {"status": "CANCELLED"},
            {"is_hidden": True},
            {"employer_id": str(uuid.uuid4())},
        ):
            rejected = await client.patch(
                f"/api/v1/jobs/{job_id}",
                json={"expected_version": 2, **protected},
                headers={**auth, "Idempotency-Key": f"edit-protected-{uuid.uuid4()}"},
            )
            assert rejected.status_code == 422, protected


async def test_edit_is_refused_once_a_request_exists(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """Pending worker requests freeze the advertised terms."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE, json=job_body(refs), headers={**auth, "Idempotency-Key": "req-edit-1"}
        )
        job_id = created.json()["job"]["id"]
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text(
                "INSERT INTO job_requests (id, job_id, worker_id, employer_id, status, "
                "sent_at, expires_at, source) VALUES (gen_random_uuid(), :job, :worker, "
                ":employer, 'PENDING', now(), now() + interval '10 minutes', 'employer_search')"
            ),
            {"job": job_id, "worker": str(worker), "employer": str(user)},
        )
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        blocked = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "title": "Terms changed after asking"},
            headers={**auth, "Idempotency-Key": "req-edit-2"},
        )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"]["reason"] == "job_has_requests"


async def test_edit_refuses_accepted_assignment_terms_rewrite(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """A synthetic assignment blocks a term rewrite even while the job is OPEN."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE, json=job_body(refs), headers={**auth, "Idempotency-Key": "assign-edit-1"}
        )
        job_id = created.json()["job"]["id"]
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text(
                "INSERT INTO booking_assignments (id, job_id, employer_id, worker_id, status, "
                "payment_mode, provider, terms_snapshot, accepted_at, booking_deadline) VALUES "
                "(gen_random_uuid(), :job, :employer, :worker, 'booked', 'RECORD_ONLY', NULL, "
                "'{\"wage_per_day_paise\": 60000}'::jsonb, now(), now() + interval '2 hours')"
            ),
            {"job": job_id, "worker": str(worker), "employer": str(user)},
        )
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        blocked = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "title": "Rewrite accepted terms"},
            headers={**auth, "Idempotency-Key": "assign-edit-2"},
        )
        cancel = await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "plans_changed"},
            headers={**auth, "Idempotency-Key": "assign-cancel-1"},
        )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"]["reason"] == "job_has_assignment"
    assert cancel.status_code == 409
    assert cancel.json()["error"]["details"]["reason"] == "job_has_assignment"
    # No history was manufactured for the refused operations.
    assert len(await _events(sessionmaker, job_id)) == 1


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


async def test_cancellation_transition_cancels_the_expiry_action(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE, json=job_body(refs), headers={**auth, "Idempotency-Key": "cancel-1"}
        )
        job_id = created.json()["job"]["id"]
        cancelled = await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "no_longer_needed"},
            headers={**auth, "Idempotency-Key": "cancel-2"},
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["job"]["status"] == "CANCELLED"
        assert cancelled.json()["job"]["cancelled_by"] == "employer"
        assert cancelled.json()["job"]["cancel_reason"] == "no_longer_needed"
        # Cancelling twice is not a second transition.
        again = await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "no_longer_needed"},
            headers={**auth, "Idempotency-Key": "cancel-3"},
        )
        assert again.status_code == 409
        assert again.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

        # An expired-shaped edit is refused, not silently applied.
        edit = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 2, "title": "Edit after cancel"},
            headers={**auth, "Idempotency-Key": "cancel-4"},
        )
        assert edit.status_code == 409
    events = await _events(sessionmaker, job_id)
    assert sorted(event.to_status for event in events) == ["CANCELLED", "OPEN"]
    cancelled_event = next(e for e in events if e.to_status == "CANCELLED")
    assert (cancelled_event.from_status, cancelled_event.to_status) == ("OPEN", "CANCELLED")
    assert cancelled_event.occurrence_key == f"job:{job_id}:cancel:v2"
    assert cancelled_event.reason == "job.cancelled:no_longer_needed"
    assert cancelled_event.actor_type == "employer"
    actions = await _actions(sessionmaker, job_id)
    assert actions[0].status == "cancelled"
    assert actions[0].cancel_reason == "job_cancelled"


async def test_cancellation_requires_settlement_when_money_exists(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """A funded tranche is never orphaned by a Prompt 10 cancellation."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE, json=job_body(refs), headers={**auth, "Idempotency-Key": "tranche-1"}
        )
        job_id = created.json()["job"]["id"]
    async with UnitOfWork(sessionmaker) as uow:
        assignment_id = str(uuid.uuid4())
        # Synthetic money shape: an assignment that was cancelled (so it is no
        # longer a live employment record), with a recorded work day and the
        # escrow tranche that hangs off it. Escrow money is keyed to the work
        # unit, never to the job row.
        await uow.session.execute(
            text(
                "INSERT INTO booking_assignments (id, job_id, employer_id, worker_id, status, "
                "payment_mode, provider, terms_snapshot, accepted_at, booking_deadline) VALUES "
                "(:id, :job, :employer, :worker, 'cancelled', 'ESCROW', 'mock', "
                "'{}'::jsonb, now(), now() + interval '2 hours')"
            ),
            {"id": assignment_id, "job": job_id, "worker": str(worker), "employer": str(user)},
        )
        work_day_id = str(uuid.uuid4())
        await uow.session.execute(
            text(
                "INSERT INTO work_days (id, assignment_id, job_id, work_date, "
                "scheduled_start_at, scheduled_end_at, agreed_wage_paise) VALUES "
                "(:id, :aid, :job, DATE '2026-12-20', "
                "TIMESTAMPTZ '2026-12-20 09:00:00+05:30', "
                "TIMESTAMPTZ '2026-12-20 17:00:00+05:30', 60000)"
            ),
            {"id": work_day_id, "aid": assignment_id, "job": job_id},
        )
        await uow.session.execute(
            text(
                "INSERT INTO escrow_tranches (assignment_id, work_day_id, kind, "
                "amount_paise, payment_mode) VALUES (:aid, :work, 'day', 60000, 'ESCROW')"
            ),
            {"aid": assignment_id, "work": work_day_id},
        )
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        blocked = await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "plans_changed"},
            headers={**auth, "Idempotency-Key": "tranche-2"},
        )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"]["reason"] == "cancellation_requires_settlement"
    assert blocked.json()["error"]["details"]["owner_prompt"] == "14"
    # The job is still OPEN and the history still has only the creation event.
    assert (await _job_row(sessionmaker, job_id)).status == "OPEN"
    assert len(await _events(sessionmaker, job_id)) == 1


async def test_worker_cancellation_is_explicitly_unsupported(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    owner, owner_sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    wsess = uuid.uuid4()
    await add_auth_session(sessionmaker, worker, wsess, frozen_clock.now())
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE,
            json=job_body(refs),
            headers={
                **headers(settings, owner, owner_sess, frozen_clock),
                "Idempotency-Key": "worker-cancel-owner-1",
            },
        )
        job_id = created.json()["job"]["id"]
        worker_headers = {
            **headers(settings, worker, wsess, frozen_clock),
            "Idempotency-Key": "worker-cancel-1",
        }
        refused = await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "other"},
            headers=worker_headers,
        )
        assert refused.status_code == 409
        assert refused.json()["error"]["details"]["reason"] == ("worker_cancellation_not_supported")
        # A worker cannot even see that a *different* job exists.
        other = await client.post(
            f"/api/v1/jobs/{uuid.uuid4()}/cancel",
            json={"reason_code": "other"},
            headers={**worker_headers, "Idempotency-Key": "worker-cancel-2"},
        )
        assert other.status_code == 404


# ---------------------------------------------------------------------------
# Idempotency and durable identity
# ---------------------------------------------------------------------------


async def test_http_idempotency_replay_returns_the_same_job_and_conflict_on_change(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        body = job_body(refs)
        key_headers = {**auth, "Idempotency-Key": "replay-key-0001"}
        first = await client.post(CREATE, json=body, headers=key_headers)
        replay = await client.post(CREATE, json=body, headers=key_headers)
        conflict = await client.post(
            CREATE,
            json=job_body(refs, title="A different job title"),
            headers=key_headers,
        )
        no_key = await client.post(CREATE, json=body, headers=auth)
    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.json()["job"]["id"] == first.json()["job"]["id"]
    assert conflict.status_code == 409
    assert no_key.status_code == 400
    async with UnitOfWork(sessionmaker) as uow:
        count = await uow.session.scalar(
            text("SELECT count(*) FROM jobs WHERE employer_id = :uid"), {"uid": str(user)}
        )
        profile = (
            await uow.session.execute(
                select(EmployerProfile).where(EmployerProfile.user_id == user)
            )
        ).scalar_one()
    assert count == 1
    assert profile.jobs_posted == 1


async def test_concurrent_creation_allocates_unique_codes(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """The sequence, not application logic, is the concurrency arbiter."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:

        async def create(index: int) -> Any:
            response = await client.post(
                CREATE,
                json=job_body(refs, title=f"Concurrent job posting {index}"),
                headers={**auth, "Idempotency-Key": f"concurrent-create-{index}"},
            )
            return response

        responses = await asyncio.gather(*[create(index) for index in range(8)])
    assert [r.status_code for r in responses] == [201] * 8, [r.text for r in responses]
    async with UnitOfWork(sessionmaker) as uow:
        codes = (
            await uow.session.execute(
                select(Job.code).where(Job.employer_id == user).order_by(Job.code)
            )
        ).scalars()
        values = list(codes)
    assert len(set(values)) == 8
    assert all(len(code.split("-")[2]) >= 6 for code in values)
