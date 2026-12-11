"""Prompt 10 job lifecycle over the real API, real PostgreSQL and real tokens.

Covers authorization, validation, the four approved transitions, editing,
cancellation safety, durable identity, counters and privacy masking.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import uuid
from typing import Any

import pytest
from app.core.config import Settings
from app.core.logging import configure_logging
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.identity import EmployerProfile, UserRoleAssignment
from app.db.models.jobs import Job, JobStatusEvent
from app.db.models.trust_ops import ScheduledAction
from app.modules.jobs.schemas import JobCancel, ReasonCode
from app.modules.jobs.service import (
    EmployerNotEligible,
    JobService,
    Principal,
    expiry_deadline,
    idle_deadline,
    start_date_deadline,
)
from app.modules.reference.seed import run_seed
from app.modules.reference.settings_service import SettingsService
from sqlalchemy import select, text

from tests.integration.jobs_support import (
    add_auth_session,
    app_settings,
    client_for,
    headers,
    job_body,
    job_create_body,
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


# ---------------------------------------------------------------------------
# Concurrent authorization (Prompt 10 evidence closure)
# ---------------------------------------------------------------------------
#
# Lock ordering actually exercised by every job mutation
# (``app/modules/jobs/repository.py``): ``users`` -> ``user_roles`` ->
# ``employer_profiles`` -> ``jobs`` -> the commitment tables ->
# ``job_status_events`` -> ``scheduled_actions``. The two regressions below
# establish the authorization linearization boundary - the ``SELECT ... FOR
# UPDATE`` on the authority rows - with two real connections, real row locks
# and explicit synchronization. Sequential requests are never presented as
# evidence of concurrent safety.


async def _count(sessionmaker: Any, sql: str, params: dict[str, Any]) -> int:
    async with UnitOfWork(sessionmaker) as uow:
        value = await uow.session.scalar(text(sql), params)
    return int(value or 0)


async def _wait_for_lock_wait(sessionmaker: Any, *, budget_seconds: float = 10.0) -> None:
    """Return once another backend is demonstrably blocked on a PostgreSQL lock.

    The synchronization condition *is* the observable under test (the real lock
    wait), so this loop ends the moment PostgreSQL reports one and raises if it
    never appears. It never sleeps for a guessed duration.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_seconds
    while True:
        async with UnitOfWork(sessionmaker) as uow:
            waiting = await uow.session.scalar(
                text("SELECT count(*) FROM pg_locks WHERE NOT granted AND pid != pg_backend_pid()")
            )
        if int(waiting or 0) > 0:
            return
        if loop.time() >= deadline:
            raise AssertionError("expected a PostgreSQL lock wait; none appeared")
        await asyncio.sleep(0.01)


async def test_concurrent_suspension_committing_before_authorization_rejects_the_mutation(
    sessionmaker: Any,
    db_engine: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: Any,
) -> None:
    """Ordering A: the authority change commits first -> the mutation is refused.

    Connection S holds the ``user_roles`` row lock inside an open suspension
    transaction. Connection M's ``JobService.create`` runs its real authorization
    chain (``users`` -> ``user_roles`` -> ``employer_profiles``) and blocks on S's
    row lock - the observed PostgreSQL lock wait. S then commits: M's blocked
    ``SELECT ... FOR UPDATE`` is served the committed ``role_status='suspended'``
    and raises ``EmployerNotEligible``.

    Committed outcomes: the suspension is durable and the rejected mutation
    leaves **nothing** behind - no job row, no status history, no ``jobs_posted``
    increment, no scheduled action and no outbox row.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    service = JobService(sessionmaker, frozen_clock, SettingsService(sessionmaker))
    principal = Principal(user_id=user, session_id=sess)

    suspension_holds_lock = asyncio.Event()
    commit_suspension = asyncio.Event()

    async def suspend_while_holding() -> None:
        async with db_engine.connect() as conn:
            trans = await conn.begin()
            await conn.execute(
                text(
                    "UPDATE user_roles SET role_status = 'suspended' "
                    "WHERE user_id = :u AND role = 'employer'"
                ),
                {"u": str(user)},
            )
            suspension_holds_lock.set()
            await commit_suspension.wait()
            await trans.commit()

    async def create_job() -> dict[str, Any]:
        async with UnitOfWork(sessionmaker) as uow:
            created = await service.create(
                uow.session, principal=principal, body=job_create_body(refs)
            )
        return created

    suspension = asyncio.create_task(suspend_while_holding())
    mutation: asyncio.Task[dict[str, Any]] | None = None
    try:
        await asyncio.wait_for(suspension_holds_lock.wait(), timeout=10)
        mutation = asyncio.create_task(create_job())
        # The mutation is genuinely blocked on the authority row lock - not
        # merely scheduled behind the suspension task.
        await _wait_for_lock_wait(sessionmaker)
        assert not mutation.done()
    finally:
        # Always release the open transaction: a failed assertion must never
        # leave the whole suite wedged behind it.
        commit_suspension.set()
        await asyncio.wait_for(suspension, timeout=10)
    assert mutation is not None
    with pytest.raises(EmployerNotEligible):
        await mutation

    assert (
        await _count(
            sessionmaker,
            "SELECT count(*) FROM jobs WHERE employer_id = :u",
            {"u": str(user)},
        )
        == 0
    )
    assert await _count(sessionmaker, "SELECT count(*) FROM job_status_events", {}) == 0
    assert await _count(sessionmaker, "SELECT count(*) FROM scheduled_actions", {}) == 0
    assert await _count(sessionmaker, "SELECT count(*) FROM outbox_events", {}) == 0
    async with UnitOfWork(sessionmaker) as uow:
        profile = (
            await uow.session.execute(
                select(EmployerProfile).where(EmployerProfile.user_id == user)
            )
        ).scalar_one()
    assert profile.jobs_posted == 0


async def test_mutation_authority_locks_serialize_a_concurrent_suspension(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordering B: the mutation's authority locks win; the suspension waits.

    The mutation holds its ``users`` -> ``user_roles`` -> ``employer_profiles``
    row locks (its authorization is established) while the suspension's
    ``UPDATE`` of the ``user_roles`` row blocks on the real row lock - the
    observed PostgreSQL lock wait - until the mutation commits. Committed
    outcomes: exactly one complete authorized creation (job, history,
    ``jobs_posted``, mandatory expiry action) - never a partially authorized
    mutation - and then the suspension commits; the next request observes it
    and is refused.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    service = JobService(sessionmaker, frozen_clock, SettingsService(sessionmaker))
    principal = Principal(user_id=user, session_id=sess)

    authority_locked = asyncio.Event()
    release_mutation = asyncio.Event()
    real_authorize = JobService._authorize_employer

    async def gated_authorize(
        self: JobService, session: TransactionSession, user_id: uuid.UUID
    ) -> Any:
        profile = await real_authorize(self, session, user_id)
        authority_locked.set()
        await release_mutation.wait()
        return profile

    monkeypatch.setattr(JobService, "_authorize_employer", gated_authorize)

    async def create_job() -> dict[str, Any]:
        async with UnitOfWork(sessionmaker) as uow:
            created = await service.create(
                uow.session, principal=principal, body=job_create_body(refs)
            )
        return created

    async def suspend() -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(
                text(
                    "UPDATE user_roles SET role_status = 'suspended' "
                    "WHERE user_id = :u AND role = 'employer'"
                ),
                {"u": str(user)},
            )

    mutation = asyncio.create_task(create_job())
    suspension: asyncio.Task[None] | None = None
    created: dict[str, Any] | None = None
    try:
        await asyncio.wait_for(authority_locked.wait(), timeout=10)
        suspension = asyncio.create_task(suspend())
        await _wait_for_lock_wait(sessionmaker)
        assert not suspension.done()
        release_mutation.set()
        created = await asyncio.wait_for(mutation, timeout=10)
    finally:
        release_mutation.set()
        await asyncio.gather(mutation, return_exceptions=True)
        if suspension is not None:
            await asyncio.gather(suspension, return_exceptions=True)
    assert created is not None

    job_id = created["job"]["id"]
    assert created["job"]["status"] == "OPEN"
    assert await _count(sessionmaker, "SELECT count(*) FROM jobs WHERE id = :j", {"j": job_id}) == 1
    assert (
        await _count(
            sessionmaker,
            "SELECT count(*) FROM job_status_events WHERE job_id = :j",
            {"j": job_id},
        )
        == 1
    )
    assert (
        await _count(
            sessionmaker,
            "SELECT count(*) FROM scheduled_actions WHERE entity_id = :j AND status = 'pending'"
            "  AND action_type = 'JOB_EXPIRE'",
            {"j": job_id},
        )
        == 1
    )
    async with UnitOfWork(sessionmaker) as uow:
        profile = (
            await uow.session.execute(
                select(EmployerProfile).where(EmployerProfile.user_id == user)
            )
        ).scalar_one()
    assert profile.jobs_posted == 1

    # The suspension committed after the serialized mutation; every later
    # request observes the committed authority change.
    with pytest.raises(EmployerNotEligible):
        async with UnitOfWork(sessionmaker) as uow:
            await service.create(
                uow.session,
                principal=principal,
                body=job_create_body(refs, title="A later attempt after suspension"),
            )


# ---------------------------------------------------------------------------
# HTTP idempotency expiry (Prompt 10 evidence closure)
# ---------------------------------------------------------------------------


async def test_idempotency_expiry_ends_dedupe_without_erasing_durable_identity(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """HTTP dedupe is a replay window, not permanent creation deduplication.

    In-window behaviour (a replay returns the same job, a conflicting body is
    ``409``) is established by
    ``test_http_idempotency_replay_returns_the_same_job_and_conflict_on_change``.
    This regression crosses the actual ``IDEMPOTENCY_TTL_SECONDS`` boundary: the
    real store sweeps the expired completed record through its real expiration
    mechanism, and the same key may then start a *new* logical creation with its
    own job, code, history row, counter bump and expiry action. The first job's
    durable evidence (code, ``create:v1`` occurrence identity) survives the
    sweep untouched: the two identity systems are independent. No permanent
    creation deduplication is claimed or introduced.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    body = job_body(refs)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        first = await client.post(
            CREATE,
            json=body,
            headers={
                **headers(settings, user, sess, frozen_clock),
                "Idempotency-Key": "ttl-expiry-0001",
            },
        )
        assert first.status_code == 201, first.text
        job_one = first.json()["job"]
        replay = await client.post(
            CREATE,
            json=body,
            headers={
                **headers(settings, user, sess, frozen_clock),
                "Idempotency-Key": "ttl-expiry-0001",
            },
        )
        assert replay.status_code == 201
        assert replay.json()["job"]["id"] == job_one["id"]

        # Cross the real replay TTL and run the actual expiration mechanism.
        frozen_clock.advance(seconds=test_settings.idempotency_ttl_seconds + 60)
        store = app_.state.idempotency_store
        async with UnitOfWork(sessionmaker) as uow:
            swept = await store.sweep_expired(uow.session)
        assert swept == 1

        # A fresh auth session and access token for the new instant: the old
        # ones are legitimately expired by now, which is unrelated to dedupe.
        session_id = uuid.uuid4()
        await add_auth_session(sessionmaker, user, session_id, frozen_clock.now())
        second = await client.post(
            CREATE,
            json=body,
            headers={
                **headers(settings, user, session_id, frozen_clock),
                "Idempotency-Key": "ttl-expiry-0001",
            },
        )
        assert second.status_code == 201, second.text
        job_two = second.json()["job"]

    assert job_two["id"] != job_one["id"]
    assert job_two["code"] != job_one["code"]

    # The new accepted logical creation has its own complete, consistent effect
    # set...
    assert (
        await _count(
            sessionmaker, "SELECT count(*) FROM jobs WHERE employer_id = :u", {"u": str(user)}
        )
        == 2
    )
    assert (
        await _count(
            sessionmaker,
            "SELECT count(*) FROM job_status_events WHERE job_id = :j",
            {"j": job_two["id"]},
        )
        == 1
    )
    assert (
        await _count(
            sessionmaker,
            "SELECT count(*) FROM scheduled_actions WHERE entity_id = :j AND status = 'pending'"
            "  AND action_type = 'JOB_EXPIRE'",
            {"j": job_two["id"]},
        )
        == 1
    )
    async with UnitOfWork(sessionmaker) as uow:
        profile = (
            await uow.session.execute(
                select(EmployerProfile).where(EmployerProfile.user_id == user)
            )
        ).scalar_one()
    assert profile.jobs_posted == 2

    # ...while the durable status-event identities of BOTH jobs survive the
    # HTTP record's expiration independently.
    events = await _events(sessionmaker, job_one["id"])
    assert [e.occurrence_key for e in events] == [f"job:{job_one['id']}:create:v1"]
    events_two = await _events(sessionmaker, job_two["id"])
    assert [e.occurrence_key for e in events_two] == [f"job:{job_two['id']}:create:v1"]


# ---------------------------------------------------------------------------
# Activity provenance (Prompt 10 evidence closure)
# ---------------------------------------------------------------------------


async def test_reads_failed_edits_and_replays_do_not_refresh_activity_provenance(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """Only a substantive authorized edit refreshes the inactivity anchor.

    GET job detail, the employer listing, a rejected validation, a stale-version
    conflict, a no-op edit and an idempotent replay must leave the *persisted*
    ``last_activity_at``, the authoritative deadline and the expiry-action
    identity untouched. Every phase is verified on the stored rows, never only
    on the response. (Creation initializes the provenance; a substantive edit
    refreshing it is covered by
    ``test_idle_bound_refreshed_by_a_substantive_edit``.)
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)

    async def snapshot() -> tuple[Any, ...]:
        job = await _job_row(sessionmaker, job_id)
        actions = await _actions(sessionmaker, job_id)
        events = await _events(sessionmaker, job_id)
        return (
            job.last_activity_at,
            job.version,
            job.updated_at,
            [(a.id, a.generation, a.run_at, dict(a.payload or {})) for a in actions],
            [e.occurrence_key for e in events],
        )

    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE,
            json=job_body(refs),
            headers={**auth, "Idempotency-Key": "prov-create"},
        )
        assert created.status_code == 201, created.text
        job_id = created.json()["job"]["id"]

        baseline = await snapshot()
        assert baseline[0] is not None  # creation initialized the provenance

        frozen_clock.advance(seconds=2 * 3600)
        # The access token is short-lived by design; re-mint it for the new
        # instant (the auth session row itself is still valid).
        auth = headers(settings, user, sess, frozen_clock)
        detail = await client.get(f"/api/v1/jobs/{job_id}", headers=auth)
        assert detail.status_code == 200
        listing = await client.get("/api/v1/me/jobs", headers=auth)
        assert listing.status_code == 200
        assert await snapshot() == baseline

        invalid = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "wage_per_day_paise": 1_500_001},
            headers={**auth, "Idempotency-Key": "prov-invalid"},
        )
        assert invalid.status_code == 422
        assert await snapshot() == baseline

        stale = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 99, "title": "Stale-version attempt"},
            headers={**auth, "Idempotency-Key": "prov-stale"},
        )
        assert stale.status_code == 409
        assert await snapshot() == baseline

        noop = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "title": "Boundary wall repair"},
            headers={**auth, "Idempotency-Key": "prov-noop"},
        )
        assert noop.status_code == 200
        assert noop.json()["changed_fields"] == []
        assert await snapshot() == baseline

        replay = await client.post(
            CREATE,
            json=job_body(refs),
            headers={**auth, "Idempotency-Key": "prov-create"},
        )
        assert replay.status_code == 201
        assert replay.json()["job"]["id"] == job_id
        assert await snapshot() == baseline


# ---------------------------------------------------------------------------
# Atomic transaction failure injection (Prompt 10 evidence closure)
# ---------------------------------------------------------------------------


async def test_creation_rolls_back_completely_when_expiry_scheduling_fails(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure of the mandatory ``JOB_EXPIRE`` scheduling rolls creation back whole.

    Injected at the scheduler boundary; whenever the injection is disarmed the
    real scheduler service runs. Committed-state evidence: after the rolled-back
    attempt there is no job, no history, no ``jobs_posted`` increment, no
    scheduled action and no outbox row - and the next attempt produces the
    complete effect set exactly once.
    """
    from app.modules.scheduler import service as scheduler_service

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    service = JobService(sessionmaker, frozen_clock, SettingsService(sessionmaker))
    principal = Principal(user_id=user, session_id=sess)

    real_schedule = scheduler_service.schedule
    armed = {"on": True}

    async def flaky_schedule(*args: Any, **kwargs: Any) -> Any:
        if armed["on"]:
            raise RuntimeError("injected mandatory-scheduling failure")
        return await real_schedule(*args, **kwargs)

    monkeypatch.setattr(scheduler_service, "schedule", flaky_schedule)

    with pytest.raises(RuntimeError, match="injected"):
        async with UnitOfWork(sessionmaker) as uow:
            await service.create(uow.session, principal=principal, body=job_create_body(refs))

    assert (
        await _count(
            sessionmaker, "SELECT count(*) FROM jobs WHERE employer_id = :u", {"u": str(user)}
        )
        == 0
    )
    assert await _count(sessionmaker, "SELECT count(*) FROM job_status_events", {}) == 0
    assert await _count(sessionmaker, "SELECT count(*) FROM scheduled_actions", {}) == 0
    assert await _count(sessionmaker, "SELECT count(*) FROM outbox_events", {}) == 0
    async with UnitOfWork(sessionmaker) as uow:
        profile = (
            await uow.session.execute(
                select(EmployerProfile).where(EmployerProfile.user_id == user)
            )
        ).scalar_one()
    assert profile.jobs_posted == 0

    armed["on"] = False
    async with UnitOfWork(sessionmaker) as uow:
        created = await service.create(uow.session, principal=principal, body=job_create_body(refs))
    job_id = created["job"]["id"]
    assert (
        await _count(
            sessionmaker, "SELECT count(*) FROM job_status_events WHERE job_id = :j", {"j": job_id}
        )
        == 1
    )
    assert (
        await _count(
            sessionmaker,
            "SELECT count(*) FROM scheduled_actions WHERE entity_id = :j AND status = 'pending'"
            "  AND action_type = 'JOB_EXPIRE'",
            {"j": job_id},
        )
        == 1
    )
    async with UnitOfWork(sessionmaker) as uow:
        profile = (
            await uow.session.execute(
                select(EmployerProfile).where(EmployerProfile.user_id == user)
            )
        ).scalar_one()
    assert profile.jobs_posted == 1


async def test_cancellation_rolls_back_when_the_notification_intent_fails(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``job.cancelled`` outbox intent is mandatory: without it nothing commits.

    Injected at the intent-write boundary (the real ``_enqueue_cancellation``
    runs whenever the injection is disarmed). Committed-state evidence: the job
    stays ``OPEN`` at v1, history still holds only the creation row, the expiry
    action is still pending and no outbox row exists; the retried cancellation
    then commits the transition and its intent together.
    """
    import app.modules.jobs.service as jobs_service_module

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    service = JobService(sessionmaker, frozen_clock, SettingsService(sessionmaker))
    principal = Principal(user_id=user, session_id=sess)
    async with UnitOfWork(sessionmaker) as uow:
        created = await service.create(uow.session, principal=principal, body=job_create_body(refs))
    job_id = uuid.UUID(created["job"]["id"])

    real_enqueue = jobs_service_module._enqueue_cancellation
    armed = {"on": True}

    def flaky_enqueue(*args: Any, **kwargs: Any) -> None:
        if armed["on"]:
            raise RuntimeError("injected notification-intent failure")
        real_enqueue(*args, **kwargs)

    monkeypatch.setattr(jobs_service_module, "_enqueue_cancellation", flaky_enqueue)

    with pytest.raises(RuntimeError, match="injected"):
        async with UnitOfWork(sessionmaker) as uow:
            await service.cancel(
                uow.session,
                principal=principal,
                job_id=job_id,
                body=JobCancel(reason_code=ReasonCode.PLANS_CHANGED),
            )

    job = await _job_row(sessionmaker, str(job_id))
    assert job.status == "OPEN"
    assert job.version == 1
    assert [e.to_status for e in await _events(sessionmaker, str(job_id))] == ["OPEN"]
    assert (
        await _count(
            sessionmaker,
            "SELECT count(*) FROM scheduled_actions WHERE entity_id = :j AND status = 'pending'"
            "  AND action_type = 'JOB_EXPIRE'",
            {"j": str(job_id)},
        )
        == 1
    )
    assert await _count(sessionmaker, "SELECT count(*) FROM outbox_events", {}) == 0

    armed["on"] = False
    async with UnitOfWork(sessionmaker) as uow:
        cancelled = await service.cancel(
            uow.session,
            principal=principal,
            job_id=job_id,
            body=JobCancel(reason_code=ReasonCode.PLANS_CHANGED),
        )
    assert cancelled["job"]["status"] == "CANCELLED"
    assert (
        await _count(
            sessionmaker,
            "SELECT count(*) FROM outbox_events WHERE event_type = 'job.cancelled' "
            "AND aggregate_id = :j",
            {"j": str(job_id)},
        )
        == 1
    )


# ---------------------------------------------------------------------------
# Log and diagnostic confidentiality (Prompt 10 evidence closure)
# ---------------------------------------------------------------------------


async def test_job_management_emits_no_private_data_in_logs_or_diagnostics(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """Real job-management paths leak no private data into any observable.

    Five representative flows run through the real ASGI app - valid creation,
    two rejected validations (service-level and schema-level), unauthorized
    access (cross-employer and worker), an edit and a cancellation - with
    distinctive synthetic markers in the private fields. The *actual* shared
    logging pipeline (structlog processors, masking, the error-handling
    ``app_error`` diagnostics) is captured to a real stream, and the markers are
    verified absent from the emitted structured logs, the error diagnostics, the
    unauthorized response projections, the status-event metadata and the outbox
    payloads. No real personal information is used.
    """
    addr_marker = "SECRET-ADDRESS-MARKER-9d2f6a"
    desc_marker = "SECRET-DESCRIPTION-MARKER-9d2f6a"
    phone = "+919800001234"
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    buffer = io.StringIO()
    # Configure AFTER create_app: the factory re-installs the root handler, and
    # from here on every emitted record - middleware, error handlers, shared
    # services - is rendered through the real pipeline into the buffer.
    configure_logging(settings, stream=buffer)

    user, sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs, phone=phone)
    outsider, outsider_sess = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    auth = headers(settings, user, sess, frozen_clock)
    body = job_body(
        refs,
        title="Confidentiality probe job",
        description=f"Dig a soak pit near the school. {desc_marker}",
        address_text=f"Plot 7, secret lane. {addr_marker}",
    )

    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE,
            json=body,
            headers={**auth, "Idempotency-Key": "confidential-create-1"},
        )
        assert created.status_code == 201, created.text
        job_id = created.json()["job"]["id"]
        # The owner legitimately sees the address in their own projection.
        assert addr_marker in created.text

        rejected = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={
                "expected_version": 1,
                "wage_per_day_paise": 1_500_001,
                "address_text": f"Changed address. {addr_marker}",
            },
            headers={**auth, "Idempotency-Key": "confidential-reject-1"},
        )
        assert rejected.status_code == 422
        assert addr_marker not in rejected.text and desc_marker not in rejected.text

        schema_rejected = await client.post(
            CREATE,
            json={**body, "title": "abcd"},
            headers={**auth, "Idempotency-Key": "confidential-reject-2"},
        )
        assert schema_rejected.status_code == 422
        assert (
            addr_marker not in schema_rejected.text
            and desc_marker not in schema_rejected.text
            and phone not in schema_rejected.text
        )

        # Unauthorized projections: a competing employer sees only the
        # indistinguishable 404 envelope; a worker sees the masked projection
        # without the private address.
        outsider_headers = headers(settings, outsider, outsider_sess, frozen_clock)
        cross = await client.get(f"/api/v1/jobs/{job_id}", headers=outsider_headers)
        assert cross.status_code == 404
        assert addr_marker not in cross.text
        cross_edit = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "title": "Hijack attempt"},
            headers={**outsider_headers, "Idempotency-Key": "confidential-cross-1"},
        )
        assert cross_edit.status_code == 404
        assert addr_marker not in cross_edit.text

        worker_session = uuid.uuid4()
        await add_auth_session(sessionmaker, worker, worker_session, frozen_clock.now())
        worker_headers = headers(settings, worker, worker_session, frozen_clock)
        worker_view = await client.get(f"/api/v1/jobs/{job_id}", headers=worker_headers)
        assert worker_view.status_code == 200
        assert addr_marker not in worker_view.text

        edited = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "title": "Confidentiality probe job v2"},
            headers={**auth, "Idempotency-Key": "confidential-edit-1"},
        )
        assert edited.status_code == 200, edited.text

        cancelled = await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "entered_in_error"},
            headers={**auth, "Idempotency-Key": "confidential-cancel-1"},
        )
        assert cancelled.status_code == 200, cancelled.text

    output = buffer.getvalue()
    assert output.strip(), "the real pipeline must have emitted records"
    for marker in (addr_marker, desc_marker, phone.lstrip("+"), "9800001234"):
        assert marker not in output, f"{marker} reached the structured log"

    # Status-event metadata and outbox payloads carry provenance, never the
    # private fields.
    async with UnitOfWork(sessionmaker) as uow:
        metas = (
            await uow.session.execute(
                text("SELECT coalesce(meta::text, '') FROM job_status_events WHERE job_id = :j"),
                {"j": job_id},
            )
        ).scalars()
        payloads = (
            await uow.session.execute(
                text("SELECT payload::text FROM outbox_events WHERE aggregate_id = :j"),
                {"j": job_id},
            )
        ).scalars()
    meta_list = list(metas)
    payload_list = list(payloads)
    for blob in meta_list + payload_list:
        assert addr_marker not in blob and desc_marker not in blob
    assert payload_list, "the cancellation must have produced its outbox intent"
    assert all(set(json.loads(p)) <= {"user_id", "job_id", "origin"} for p in payload_list)
