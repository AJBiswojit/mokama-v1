"""Prompt 11 §34 items 2-3: binding ranking and eligibility on real PostgreSQL.

The SQL score expression must mirror :mod:`app.modules.discovery.ranking`
operation for operation (parity asserted row by row against the database),
the E12 weight/tie-break/fairness rules govern order, and the eligibility
matrix admits exactly the approved candidate set.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from app.core.uow import UnitOfWork
from app.db.models.identity import (
    Consent,
    EmployerProfile,
    UserRoleAssignment,
    WorkerProfile,
)
from app.db.models.jobs import JobRequest, MatchBlast
from app.modules.discovery import ranking, repository
from sqlalchemy import select

from tests.integration.discovery_support import (
    add_booking_assignment,
    add_booking_reservation,
    add_honour_event,
    add_job_row,
    job_row,
    make_worker_profile,
)

NOW = dt.datetime(2026, 12, 10, 6, 0, tzinfo=dt.UTC)


async def _search_rows(
    sessions: Any,
    *,
    actor: uuid.UUID,
    now: dt.datetime,
    **kwargs: Any,
) -> list[Any]:
    """Raw CandidateRow list straight from the repository (parity checks)."""
    async with UnitOfWork(sessions) as uow:
        result = await repository.search_candidates(
            uow.session,
            actor_user_id=actor,
            now=now,
            anchor_block_id=kwargs.pop("anchor_block_id", None),
            anchor_district_id=kwargs.pop("anchor_district_id", None),
            anchor_pincode=kwargs.pop("anchor_pincode", None),
            trade_id=kwargs.pop("trade_id", None),
            district_id=kwargs.pop("district_id", None),
            block_id=kwargs.pop("block_id", None),
            pincode=kwargs.pop("pincode", None),
            min_honour=kwargs.pop("min_honour", None),
            available_only=kwargs.pop("available_only", False),
            job_id=kwargs.pop("job_id", None),
            job_params=kwargs.pop("job_params", None),
            cursor_keys=None,
            limit=kwargs.pop("limit", 50),
        )

    return result


async def employer_profile_row(sessions: Any, user_id: uuid.UUID) -> uuid.UUID:
    async with UnitOfWork(sessions) as uow:
        result = (
            await uow.session.execute(
                select(EmployerProfile.id).where(EmployerProfile.user_id == user_id)
            )
        ).scalar_one()
    return result  # type: ignore[no-any-return]


async def worker_profile_row(sessions: Any, user_id: uuid.UUID) -> WorkerProfile:
    async with UnitOfWork(sessions) as uow:
        result = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == user_id))
        ).scalar_one()
    return result  # type: ignore[no-any-return]


async def _employer(sessions: Any, now: dt.datetime, refs: dict[str, uuid.UUID]) -> uuid.UUID:
    from tests.integration.jobs_support import make_employer

    user_id, _session = await make_employer(sessions, now=now, refs=refs)
    return user_id


# ---------------------------------------------------------------------------
# §34 item 2: ranking
# ---------------------------------------------------------------------------


async def test_sql_score_matches_the_python_mirror_for_every_candidate(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """SQLAlchemy expression parity: the database computes exactly the Python score."""
    from tests.integration.jobs_support import reference_data

    refs = await reference_data(sessionmaker)
    employer = await _employer(sessionmaker, NOW, refs)
    worker_ids = []
    # A spread of inputs: honour extremes, response edges, experience clamp,
    # newcomer boost and each proximity tier.
    profiles: list[dict[str, Any]] = [
        {
            "honour_score": 100,
            "jobs_completed": 10,
            "experience_years": 25,
            "avg_response_seconds": 100,
        },
        {
            "honour_score": 0,
            "jobs_completed": 0,
            "experience_years": 0,
            "avg_response_seconds": 900,
        },
        {
            "honour_score": 73,
            "jobs_completed": 2,
            "experience_years": 7,
            "avg_response_seconds": 180,
        },
        {
            "honour_score": 41,
            "jobs_completed": 5,
            "experience_years": 3,
            "avg_response_seconds": 600,
        },
        {
            "honour_score": 50,
            "jobs_completed": 1,
            "experience_years": 10,
            "avg_response_seconds": 300,
        },
        {
            "honour_score": 64,
            "jobs_completed": 3,
            "experience_years": 5,
            "avg_response_seconds": None,
        },
    ]
    for index, values in enumerate(profiles):
        worker_ids.append(await make_worker_profile(sessionmaker, now=NOW, refs=refs, **values))
        async with UnitOfWork(sessionmaker) as uow:
            profile = (
                await uow.session.execute(
                    select(WorkerProfile).where(WorkerProfile.user_id == worker_ids[-1])
                )
            ).scalar_one()
            profile.updated_at = NOW - dt.timedelta(minutes=index)
    # Reliable history for the first worker: one completed inside the window.
    await add_honour_event(
        sessionmaker,
        user_id=worker_ids[0],
        event_type="completed_work",
        created_at=NOW - dt.timedelta(days=10),
        sequence_no=1,
    )

    rows = await _search_rows(
        sessionmaker,
        actor=employer,
        now=NOW,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
    )
    assert {row.user_id for row in rows} == set(worker_ids)
    for row in rows:
        expected = ranking.breakdown(
            honour_score=row.honour_score,
            proximity=row.proximity,
            completed=row.rel_completed,
            no_shows=row.rel_no_shows,
            avg_response_seconds=row.avg_response_seconds,
            experience_years=row.experience_years,
            jobs_completed=row.jobs_completed,
        )
        assert abs(row.score - expected.score) < 1e-9, row.user_id
        assert 0.0 <= row.score <= 100.0


async def test_reliability_window_reversals_and_no_response_independence(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """M6: 90-day non-reversed occurrences only; no_responses never contributes."""
    from tests.integration.jobs_support import reference_data

    refs = await reference_data(sessionmaker)
    employer = await _employer(sessionmaker, NOW, refs)
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    # Inside window: completed. Outside: no-show (must not count). Reversed:
    # original completed + its correction (neither counts).
    inside = await add_honour_event(
        sessionmaker,
        user_id=worker,
        event_type="completed_work",
        created_at=NOW - dt.timedelta(days=89),
        sequence_no=1,
    )
    await add_honour_event(
        sessionmaker,
        user_id=worker,
        event_type="worker_no_show",
        created_at=NOW - dt.timedelta(days=91),
        sequence_no=2,
    )
    reversed_original = await add_honour_event(
        sessionmaker,
        user_id=worker,
        event_type="completed_work",
        created_at=NOW - dt.timedelta(days=5),
        sequence_no=3,
    )
    await add_honour_event(
        sessionmaker,
        user_id=worker,
        event_type="completed_work",
        created_at=NOW - dt.timedelta(days=4),
        sequence_no=4,
        reverses_event_id=reversed_original.id,
    )
    rows = await _search_rows(
        sessionmaker,
        actor=employer,
        now=NOW,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
    )
    (row,) = rows
    assert row.rel_completed == 1
    assert row.rel_no_shows == 0
    assert inside is not None


async def test_proximity_order_block_beats_pincode_beats_district(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """E12 geography order with every other factor held equal."""
    from app.db.models.reference import Block

    from tests.integration.jobs_support import reference_data

    refs = await reference_data(sessionmaker)
    other = await reference_data(sessionmaker, label="Elsewhere")
    employer = await _employer(sessionmaker, NOW, refs)
    common: dict[str, Any] = {"honour_score": 50, "jobs_completed": 5, "experience_years": 5}
    same_block = await make_worker_profile(sessionmaker, now=NOW, refs=refs, **common)
    same_pincode_elsewhere = await make_worker_profile(
        sessionmaker, now=NOW, refs=other, pincode="752100", **common
    )
    # A second block inside the anchor's district keeps the location chain
    # consistent while matching district only.
    second_block = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            Block(id=second_block, district_id=refs["district"], name_en="Second Block")
        )
    same_district = await make_worker_profile(
        sessionmaker,
        now=NOW,
        refs=refs,
        pincode="751001",
        block_id=second_block,
        **common,
    )
    elsewhere = await make_worker_profile(
        sessionmaker, now=NOW, refs=other, pincode="751001", **common
    )
    rows = await _search_rows(
        sessionmaker,
        actor=employer,
        now=NOW,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
    )
    order = [row.user_id for row in rows]
    assert order.index(same_block) < order.index(same_pincode_elsewhere)
    assert order.index(same_pincode_elsewhere) < order.index(same_district)
    assert order.index(same_district) < order.index(elsewhere)
    assert rows[-1].proximity == ranking.PROXIMITY_OTHER
    assert rows[0].proximity == ranking.PROXIMITY_BLOCK


async def test_tie_break_is_score_then_updated_at_desc_then_id_asc(
    sessionmaker: Any, truncate_tables: None
) -> None:
    from tests.integration.jobs_support import reference_data

    refs = await reference_data(sessionmaker)
    employer = await _employer(sessionmaker, NOW, refs)
    first = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    second = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    async with UnitOfWork(sessionmaker) as uow:
        for index, worker_id in enumerate((first, second)):
            profile = (
                await uow.session.execute(
                    select(WorkerProfile).where(WorkerProfile.user_id == worker_id)
                )
            ).scalar_one()
            profile.updated_at = NOW - dt.timedelta(minutes=index)
    rows = await _search_rows(
        sessionmaker,
        actor=employer,
        now=NOW,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
    )
    assert rows[0].user_id == first  # newer updated_at first
    assert rows[1].user_id == second
    # With identical timestamps the id ASC tie-break decides deterministically.
    async with UnitOfWork(sessionmaker) as uow:
        for worker_id in (first, second):
            profile = (
                await uow.session.execute(
                    select(WorkerProfile).where(WorkerProfile.user_id == worker_id)
                )
            ).scalar_one()
            profile.updated_at = NOW
    rows = await _search_rows(
        sessionmaker,
        actor=employer,
        now=NOW,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
    )
    assert [row.user_id for row in rows] == sorted([first, second])


async def test_newcomer_boost_applies_exactly_below_three_jobs(
    sessionmaker: Any, truncate_tables: None
) -> None:
    from tests.integration.jobs_support import reference_data

    refs = await reference_data(sessionmaker)
    employer = await _employer(sessionmaker, NOW, refs)
    newcomer = await make_worker_profile(sessionmaker, now=NOW, refs=refs, jobs_completed=2)
    established = await make_worker_profile(sessionmaker, now=NOW, refs=refs, jobs_completed=3)
    rows = await _search_rows(
        sessionmaker,
        actor=employer,
        now=NOW,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
    )
    by_id = {row.user_id: row for row in rows}
    newcomer_score = ranking.breakdown(
        honour_score=50,
        proximity=ranking.PROXIMITY_BLOCK,
        completed=0,
        no_shows=0,
        avg_response_seconds=None,
        experience_years=3,
        jobs_completed=2,
    ).score
    established_score = ranking.breakdown(
        honour_score=50,
        proximity=ranking.PROXIMITY_BLOCK,
        completed=0,
        no_shows=0,
        avg_response_seconds=None,
        experience_years=3,
        jobs_completed=3,
    ).score
    assert abs((newcomer_score - established_score) - 5.0) < 1e-9
    assert by_id[newcomer].score > by_id[established].score


# ---------------------------------------------------------------------------
# §34 item 3: eligibility
# ---------------------------------------------------------------------------


async def _single_search_ids(
    sessionmaker: Any, *, actor: uuid.UUID, **kwargs: Any
) -> set[uuid.UUID]:
    rows = await _search_rows(sessionmaker, actor=actor, now=NOW, **kwargs)
    return {row.user_id for row in rows}


async def test_eligibility_matrix_excludes_every_denied_state(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """One query, ten fixtures: exactly the eligible workers come back."""
    from tests.integration.jobs_support import reference_data

    refs = await reference_data(sessionmaker)
    employer = await _employer(sessionmaker, NOW, refs)
    eligible = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    _incomplete = await make_worker_profile(
        sessionmaker, now=NOW, refs=refs, profile_completeness=80
    )
    _inactive_role = await make_worker_profile(
        sessionmaker, now=NOW, refs=refs, role_status="suspended"
    )
    _suspended_account = await make_worker_profile(
        sessionmaker, now=NOW, refs=refs, account_status="suspended"
    )
    _minor = await make_worker_profile(sessionmaker, now=NOW, refs=refs, adult="unknown")
    _no_consents = await make_worker_profile(sessionmaker, now=NOW, refs=refs, consents=False)
    hidden_role = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    async with UnitOfWork(sessionmaker) as uow:
        role = (
            await uow.session.execute(
                select(UserRoleAssignment).where(
                    UserRoleAssignment.user_id == hidden_role,
                    UserRoleAssignment.role == "worker",
                )
            )
        ).scalar_one()
        role.role_status = "rejected"
    withdrawn = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    async with UnitOfWork(sessionmaker) as uow:
        consent = (
            (await uow.session.execute(select(Consent).where(Consent.user_id == withdrawn)))
            .scalars()
            .first()
        )
        assert consent is not None
        consent.withdrawn_at = NOW
    stale_version = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    async with UnitOfWork(sessionmaker) as uow:
        for consent in (
            await uow.session.execute(select(Consent).where(Consent.user_id == stale_version))
        ).scalars():
            consent.version = "terms-test-v0"

    ids = await _single_search_ids(
        sessionmaker,
        actor=employer,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
    )
    assert ids == {eligible}


async def test_asked_interested_and_blasted_workers_are_never_reselected(
    sessionmaker: Any, truncate_tables: None
) -> None:
    from app.db.models.identity import EmployerProfile

    from tests.integration.jobs_support import make_employer, reference_data

    refs = await reference_data(sessionmaker)
    employer, _s = await make_employer(sessionmaker, now=NOW, refs=refs)
    async with UnitOfWork(sessionmaker) as uow:
        employer_profile_id = (
            await uow.session.execute(
                select(EmployerProfile.id).where(EmployerProfile.user_id == employer)
            )
        ).scalar_one()
    job_id = await add_job_row(
        sessionmaker,
        employer_id=employer,
        employer_profile_id=employer_profile_id,
        refs=refs,
        now=NOW,
        start_date=dt.date(2026, 12, 20),
    )
    asked = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    blasted = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    interested = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    clean = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            JobRequest(
                job_id=job_id,
                worker_id=asked,
                employer_id=employer,
                sent_at=NOW,
                expires_at=NOW + dt.timedelta(days=1),
                source="employer_search",
            )
        )
        uow.session.raw.add(
            MatchBlast(
                job_id=job_id,
                worker_id=blasted,
                tier="block",
                channel="in_app",
                sent_at=NOW,
            )
        )
        from app.db.models.jobs import JobInterest

        uow.session.raw.add(
            JobInterest(
                job_id=job_id,
                worker_id=interested,
                status="ACTIVE",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    job_params = {
        "trade_id": refs["trade"],
        "start_date": dt.date(2026, 12, 20),
        "end_date": dt.date(2026, 12, 20),
        "shift_ranges": [
            (
                dt.datetime(2026, 12, 20, 3, 30, tzinfo=dt.UTC),
                dt.datetime(2026, 12, 20, 11, 30, tzinfo=dt.UTC),
            )
        ],
    }
    ids = await _single_search_ids(
        sessionmaker,
        actor=employer,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
        job_id=job_id,
        job_params=job_params,
    )
    assert ids == {clean}


async def test_available_only_false_never_admits_unavailable_workers_to_job_sets(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Directory search may show unavailable workers; eligible-candidate sets never do."""
    from tests.integration.jobs_support import reference_data

    refs = await reference_data(sessionmaker)
    employer = await _employer(sessionmaker, NOW, refs)
    available = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    stale_available = await make_worker_profile(
        sessionmaker,
        now=NOW,
        refs=refs,
        is_available=True,
        available_updated_at=NOW - dt.timedelta(hours=25),
    )
    unavailable = await make_worker_profile(sessionmaker, now=NOW, refs=refs, is_available=False)
    directory = await _single_search_ids(
        sessionmaker,
        actor=employer,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
        available_only=False,
    )
    assert {available, stale_available, unavailable} <= directory
    job_params = {
        "trade_id": refs["trade"],
        "start_date": dt.date(2026, 12, 20),
        "end_date": dt.date(2026, 12, 20),
        "shift_ranges": [
            (
                dt.datetime(2026, 12, 20, 3, 30, tzinfo=dt.UTC),
                dt.datetime(2026, 12, 20, 11, 30, tzinfo=dt.UTC),
            )
        ],
    }
    job_ids = await _single_search_ids(
        sessionmaker,
        actor=employer,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
        job_params=job_params,
    )
    assert job_ids == {available}


async def test_booking_overlap_exclusions_reservation_assignment_and_free(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Synthetic Prompt 12 fixtures prove the exclusion contract only."""
    from tests.integration.jobs_support import make_employer, reference_data

    refs = await reference_data(sessionmaker)
    employer_user, _s = await make_employer(sessionmaker, now=NOW, refs=refs)
    from app.db.models.identity import EmployerProfile

    async with UnitOfWork(sessionmaker) as uow:
        employer_profile_id = (
            await uow.session.execute(
                select(EmployerProfile.id).where(EmployerProfile.user_id == employer_user)
            )
        ).scalar_one()
    searched_job = await add_job_row(
        sessionmaker,
        employer_id=employer_user,
        employer_profile_id=employer_profile_id,
        refs=refs,
        now=NOW,
        start_date=dt.date(2026, 12, 20),
    )
    job_params = {
        "trade_id": refs["trade"],
        "start_date": dt.date(2026, 12, 20),
        "end_date": dt.date(2026, 12, 20),
        "shift_ranges": [
            (
                dt.datetime(2026, 12, 20, 3, 30, tzinfo=dt.UTC),
                dt.datetime(2026, 12, 20, 11, 30, tzinfo=dt.UTC),
            )
        ],
    }
    # Worker A: an active reservation whose slot overlaps the shift (their
    # assignment itself is terminal, so only the reservation can exclude them).
    reserved = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    assignment_a = await add_booking_assignment(
        sessionmaker,
        worker_id=reserved,
        job_id=searched_job,
        employer_id=employer_user,
        now=NOW,
        status="completed",
    )
    await add_booking_reservation(
        sessionmaker,
        assignment_id=assignment_a,
        worker_id=reserved,
        start=dt.datetime(2026, 12, 20, 4, 0, tzinfo=dt.UTC),
        end=dt.datetime(2026, 12, 20, 6, 0, tzinfo=dt.UTC),
    )
    # Worker B: an active assignment on an overlapping job date span.
    assigned = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    other_job = await add_job_row(
        sessionmaker,
        employer_id=employer_user,
        employer_profile_id=employer_profile_id,
        refs=refs,
        now=NOW,
        start_date=dt.date(2026, 12, 19),
        end_date=dt.date(2026, 12, 21),
    )
    await add_booking_assignment(
        sessionmaker,
        worker_id=assigned,
        job_id=other_job,
        employer_id=employer_user,
        now=NOW,
        status="booked",
    )
    # Worker C: a booked assignment on a far-away date span does not exclude.
    free = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    far_job = await add_job_row(
        sessionmaker,
        employer_id=employer_user,
        employer_profile_id=employer_profile_id,
        refs=refs,
        now=NOW,
        start_date=dt.date(2027, 1, 5),
    )
    await add_booking_assignment(
        sessionmaker,
        worker_id=free,
        job_id=far_job,
        employer_id=employer_user,
        now=NOW,
        status="booked",
    )
    ids = await _single_search_ids(
        sessionmaker,
        actor=employer_user,
        anchor_block_id=refs["block"],
        anchor_district_id=refs["district"],
        anchor_pincode="752100",
        job_id=searched_job,
        job_params=job_params,
    )
    assert ids == {free}


async def test_user_blocks_exclude_bidirectionally_and_pincode_never_forges(
    sessionmaker: Any, truncate_tables: None
) -> None:
    from tests.integration.jobs_support import reference_data

    refs = await reference_data(sessionmaker)
    employer = await _employer(sessionmaker, NOW, refs)
    blocked = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    blocker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    clean = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    from app.db.models.trust_ops import UserBlock

    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(UserBlock(blocker_user_id=employer, subject_user_id=blocked))
        uow.session.raw.add(UserBlock(blocker_user_id=blocker, subject_user_id=employer))
    # Invalid or missing pincodes never *match* the pincode anchor (U-3):
    # they stay discoverable but score as PROXIMITY_OTHER, never 0.7.
    no_pincode = await make_worker_profile(sessionmaker, now=NOW, refs=refs, pincode=None)
    bad_pincode = await make_worker_profile(sessionmaker, now=NOW, refs=refs, pincode="75210")
    rows = await _search_rows(
        sessionmaker,
        actor=employer,
        now=NOW,
        anchor_block_id=None,
        anchor_district_id=None,
        anchor_pincode="752100",
    )
    by_id = {row.user_id: row for row in rows}
    assert blocked not in by_id
    assert blocker not in by_id
    assert by_id[clean].proximity == ranking.PROXIMITY_PINCODE
    assert by_id[no_pincode].proximity == ranking.PROXIMITY_OTHER
    assert by_id[bad_pincode].proximity == ranking.PROXIMITY_OTHER


# ---------------------------------------------------------------------------
# D-11-15: the work-start gate is the employment-local first-shift instant
# ---------------------------------------------------------------------------


async def test_work_start_gate_is_the_first_shift_instant_not_a_calendar_date(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Same-day eligibility (D-11-15).

    The binding rule is the Prompt 10 creation contract
    (``JobService._require_not_started``): a job is not-yet-started while
    ``now < start_date @ start_time`` in ``Asia/Kolkata``. A later shift *today*
    is therefore a legitimate OPEN job and must stay discoverable — the earlier
    date-only reading hid it, which was an unapproved same-day restriction.
    The SQL feed predicate and the Python eligibility predicate must agree.
    """
    from tests.integration.jobs_support import make_employer, reference_data

    refs = await reference_data(sessionmaker)
    employer, _sid = await make_employer(sessionmaker, now=NOW, refs=refs)
    employer_profile_id = await employer_profile_row(sessionmaker, employer)

    # NOW is 2026-12-10T06:00Z = 11:30 IST on the 10th.
    today = dt.date(2026, 12, 10)
    # Later shift today: starts 14:00 IST, still ahead of 11:30 IST.
    not_started = await add_job_row(
        sessionmaker,
        employer_id=employer,
        employer_profile_id=employer_profile_id,
        refs=refs,
        now=NOW,
        start_date=today,
        start_time=dt.time(14, 0),
    )
    # Exact boundary: start_time == now (11:30 IST) means work has begun.
    boundary = await add_job_row(
        sessionmaker,
        employer_id=employer,
        employer_profile_id=employer_profile_id,
        refs=refs,
        now=NOW,
        start_date=today,
        start_time=dt.time(11, 30),
    )
    # Already-started: 09:00 IST shift today.
    started = await add_job_row(
        sessionmaker,
        employer_id=employer,
        employer_profile_id=employer_profile_id,
        refs=refs,
        now=NOW,
        start_date=today,
        start_time=dt.time(9, 0),
    )
    # Future date: always ahead regardless of the clock time.
    future = await add_job_row(
        sessionmaker,
        employer_id=employer,
        employer_profile_id=employer_profile_id,
        refs=refs,
        now=NOW,
        start_date=dt.date(2026, 12, 11),
        start_time=dt.time(0, 5),
    )

    from app.modules.discovery.service import job_interest_eligible, job_not_started

    rows: dict[uuid.UUID, Any] = {}
    for job_id in (not_started, boundary, started, future):
        rows[job_id] = await job_row(sessionmaker, job_id)

    # Python predicate: exactly "the first shift has not begun".
    assert job_not_started(rows[not_started], now=NOW) is True
    assert job_not_started(rows[boundary], now=NOW) is False
    assert job_not_started(rows[started], now=NOW) is False
    assert job_not_started(rows[future], now=NOW) is True

    # It is the work-start reason, and only that, at each boundary.
    assert job_interest_eligible(rows[not_started], now=NOW) == (True, None)
    assert job_interest_eligible(rows[boundary], now=NOW) == (False, "job_already_started")
    assert job_interest_eligible(rows[started], now=NOW) == (False, "job_already_started")
    assert job_interest_eligible(rows[future], now=NOW) == (True, None)


async def test_feed_start_predicate_matches_the_python_rule_for_every_job(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """SQL/Python parity for the feed's work-start predicate (D-11-15).

    The feed filters in SQL; the handlers revalidate in Python. Both must admit
    exactly the same jobs, or a worker would be shown a job they cannot then
    express interest in.
    """
    from app.modules.discovery import repository as repo
    from app.modules.discovery.service import job_interest_eligible

    from tests.integration.jobs_support import make_employer, reference_data

    refs = await reference_data(sessionmaker)
    employer, _sid = await make_employer(sessionmaker, now=NOW, refs=refs)
    employer_profile_id = await employer_profile_row(sessionmaker, employer)
    worker_user = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    worker = await worker_profile_row(sessionmaker, worker_user)

    today = dt.date(2026, 12, 10)
    # Same trade and district so only the work-start gate can exclude.
    cases = [
        (today, dt.time(14, 0)),  # later today -> eligible
        (today, dt.time(11, 30)),  # exactly now -> started
        (today, dt.time(9, 0)),  # earlier today -> started
        (dt.date(2026, 12, 11), dt.time(0, 5)),  # tomorrow -> eligible
        (dt.date(2026, 12, 9), dt.time(23, 0)),  # yesterday -> started
    ]
    job_ids: list[uuid.UUID] = []
    for start_date, start_time in cases:
        job_ids.append(
            await add_job_row(
                sessionmaker,
                employer_id=employer,
                employer_profile_id=employer_profile_id,
                refs=refs,
                now=NOW,
                start_date=start_date,
                start_time=start_time,
                shift_end_time=dt.time(23, 59) if start_time > dt.time(12, 0) else dt.time(23, 0),
            )
        )

    async with UnitOfWork(sessionmaker) as uow:
        feed_rows = await repo.feed_jobs(
            uow.session, worker_user_id=worker_user, worker=worker, now=NOW, limit=50
        )
    feed_ids = {row.job_id for row in feed_rows}

    # Python truth per job, computed from the persisted row.
    for job_id in job_ids:
        row = await job_row(sessionmaker, job_id)
        eligible, reason = job_interest_eligible(row, now=NOW)
        if eligible:
            assert job_id in feed_ids, f"{row.start_date} {row.start_time} should be in feed"
        else:
            assert reason == "job_already_started"
            assert job_id not in feed_ids, f"{row.start_date} {row.start_time} must not be in feed"

    # And the specific same-day outcome the correction is about.
    same_day = await job_row(sessionmaker, job_ids[0])
    assert same_day.start_date == today
    assert job_ids[0] in feed_ids


async def test_consent_is_role_scoped_for_workers_and_employers(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """D-11-13 regression: consent must be matched on the *acting* role.

    A dual-role account may hold an employer consent but not a worker consent
    (or vice versa). Sharing one unscoped lookup would let an employer's terms
    acceptance satisfy the worker discovery requirement. This asserts the real
    repository predicates on both roles against one account.
    """
    from app.db.models.identity import Consent
    from app.modules.jobs import repository as jobs_repo

    from tests.integration.jobs_support import reference_data

    refs = await reference_data(sessionmaker)
    user_id = await make_worker_profile(sessionmaker, now=NOW, refs=refs, consents=False)

    # Only an EMPLOYER consent exists for this account.
    async with UnitOfWork(sessionmaker) as uow:
        for notice in ("terms", "privacy_notice"):
            uow.session.raw.add(
                Consent(
                    user_id=user_id,
                    role="employer",
                    consent_type=notice,
                    version="v1",
                    content_sha256="a" * 64,
                    language="en",
                    granted=True,
                    granted_at=NOW,
                    created_at=NOW,
                    ip_hash="e" * 64,
                    user_agent="synthetic-test",
                )
            )

    async with UnitOfWork(sessionmaker) as uow:
        worker_terms = await jobs_repo.latest_consent(
            uow.session, user_id=user_id, consent_type="terms", role="worker"
        )
    assert worker_terms is None, "an employer consent must never satisfy a worker check"

    async with UnitOfWork(sessionmaker) as uow:
        employer_terms = await jobs_repo.latest_consent(
            uow.session, user_id=user_id, consent_type="terms"
        )
    assert employer_terms is not None
    assert employer_terms.role == "employer"
