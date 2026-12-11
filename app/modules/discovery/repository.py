"""Database-side discovery queries (Prompt 11): SQL only, no business rules.

Every eligibility filter is a SQL predicate; the entire worker population is
never loaded into application memory. Candidate scoring is computed by one SQL
expression that mirrors :mod:`app.modules.discovery.ranking` operation for
operation (asserted in tests), and ordering is deterministic: score DESC,
``updated_at`` DESC, UUID ASC (or the feed's documented recency/proximity
order). Locking helpers follow the documented Prompt 11 order: employer chain
(``users`` -> ``user_roles`` -> ``employer_profiles``, the Prompt 10 contract),
then the job row (M8 head), then worker chains (``users`` -> ``user_roles`` ->
``worker_profiles``) in ascending user-id order.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import and_, case, exists, false, func, literal, or_, select, true

from app.core.uow import TransactionSession
from app.db.models.identity import (
    Consent,
    EmployerProfile,
    User,
    UserRoleAssignment,
    WorkerProfile,
    WorkerTrade,
)
from app.db.models.jobs import (
    BookingAssignment,
    BookingReservation,
    Job,
    JobInterest,
    JobInterestEvent,
    JobRequest,
    MatchBlast,
)
from app.db.models.reference import Trade
from app.db.models.trust_ops import HonourEvent, UserBlock
from app.modules.discovery import ranking
from app.modules.discovery.eligibility import (
    ACTIVE_ACCOUNT_STATUS,
    ACTIVE_ASSIGNMENT_STATES,
    ACTIVE_ROLE_STATUS,
    ADULT_ELIGIBLE_STATES,
    INTEREST_ACTIVE,
    INTEREST_REQUESTED,
    INTEREST_WITHDRAWN,
    IST,
    REQUIRED_NOTICE_TYPES,
    WORKER_PROFILE_COMPLETE,
    WORKER_ROLE,
)
from app.modules.users.service import notice_expectations

# ---------------------------------------------------------------------------
# Result rows
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CandidateRow:
    """One scored candidate: identity, approved display fields and score keys."""

    user_id: uuid.UUID
    profile_id: uuid.UUID
    full_name: str | None
    photo_file_id: uuid.UUID | None
    district_id: uuid.UUID | None
    block_id: uuid.UUID | None
    pincode: str | None
    experience_years: int
    honour_score: int
    honour_label: str
    jobs_completed: int
    is_available: bool
    available_updated_at: dt.datetime | None
    updated_at: dt.datetime
    avg_response_seconds: int | None
    rel_completed: int
    rel_no_shows: int
    score: float
    proximity: float


@dataclass(frozen=True, slots=True)
class FeedJobRow:
    job_id: uuid.UUID
    created_at: dt.datetime
    proximity: float
    payload: Any  # the ORM Job row for the masking projection


# ---------------------------------------------------------------------------
# SQL score expression (mirrors app.modules.discovery.ranking)
# ---------------------------------------------------------------------------

_PINCODE_RE = "^[0-9]{6}$"


def _honour_counts(window_start: dt.datetime, now: dt.datetime) -> Any:
    """LATERAL aggregate of the rolling 90-day verified work/no-show history.

    Only non-reversed ``completed_work`` / ``worker_no_show`` occurrences count
    (Part M6): reversal rows themselves are excluded (``reverses_event_id IS
    NULL``) and an original finding that some correction reverses is excluded
    through the authoritative reversal link. Zero-effective upheld findings at
    the score boundary still count: the business fact, not the effective delta,
    is the authority.
    """
    he = HonourEvent.__table__.alias("he")
    rev = HonourEvent.__table__.alias("rev")
    return (
        select(
            func.coalesce(func.count().filter(he.c.event_type == "completed_work"), 0).label(
                "completed"
            ),
            func.coalesce(func.count().filter(he.c.event_type == "worker_no_show"), 0).label(
                "no_shows"
            ),
        )
        .select_from(he)
        .where(
            he.c.user_id == WorkerProfile.user_id,
            he.c.role == WORKER_ROLE,
            he.c.event_type.in_(("completed_work", "worker_no_show")),
            he.c.created_at >= window_start,
            he.c.created_at <= now,
            he.c.reverses_event_id.is_(None),
            ~exists(select(1).select_from(rev).where(rev.c.reverses_event_id == he.c.id)),
        )
        .correlate(WorkerProfile)
        .lateral("honour_counts")
    )


def _proximity_expression(
    anchor_block_id: uuid.UUID | None,
    anchor_district_id: uuid.UUID | None,
    anchor_pincode: str | None,
) -> Any:
    """Recovered E12 predicate order: block 1.0, pincode 0.7, district 0.6, else 0.2."""
    block_ok = and_(
        WorkerProfile.block_id.is_not(None),
        WorkerProfile.block_id == anchor_block_id,
    )
    if anchor_pincode is not None and len(anchor_pincode) == 6 and anchor_pincode.isdigit():
        pincode_ok = and_(
            WorkerProfile.pincode.op("~")(_PINCODE_RE),
            WorkerProfile.pincode == anchor_pincode,
        )
    else:
        pincode_ok = literal(False)
    district_ok = and_(
        WorkerProfile.district_id.is_not(None),
        WorkerProfile.district_id == anchor_district_id,
    )
    return case(
        (block_ok, ranking.PROXIMITY_BLOCK),
        (pincode_ok, ranking.PROXIMITY_PINCODE),
        (district_ok, ranking.PROXIMITY_DISTRICT),
        else_=ranking.PROXIMITY_OTHER,
    )


def _blast_tier_expression(
    anchor_block_id: uuid.UUID | None,
    anchor_district_id: uuid.UUID | None,
    anchor_pincode: str | None,
) -> Any:
    """Part M6 tier classification in the faithful if/elif order (block,
    district, then pincode *outside* the district). Distinct from proximity."""
    block_ok = and_(
        WorkerProfile.block_id.is_not(None),
        WorkerProfile.block_id == anchor_block_id,
    )
    district_ok = and_(
        WorkerProfile.district_id.is_not(None),
        WorkerProfile.district_id == anchor_district_id,
    )
    if anchor_pincode is not None and len(anchor_pincode) == 6 and anchor_pincode.isdigit():
        pincode_ok = and_(
            WorkerProfile.pincode.op("~")(_PINCODE_RE),
            WorkerProfile.pincode == anchor_pincode,
        )
    else:
        pincode_ok = literal(False)
    return case(
        (block_ok, "block"),
        (district_ok, "district"),
        (pincode_ok, "pincode"),
        else_=None,
    )


def _response_speed_expression() -> Any:
    s = WorkerProfile.avg_response_seconds
    return case(
        (s.is_(None), ranking.RESPONSE_UNKNOWN),
        (s < 0, ranking.RESPONSE_UNKNOWN),
        (s <= ranking.RESPONSE_FAST_SECONDS, 1.0),
        (s >= ranking.RESPONSE_ZERO_SECONDS, 0.0),
        else_=(float(ranking.RESPONSE_ZERO_SECONDS) - s)
        / float(ranking.RESPONSE_ZERO_SECONDS - ranking.RESPONSE_FAST_SECONDS),
    )


def _score_expression(honour_counts: Any, proximity_expr: Any) -> Any:
    """The E12+M6 binding score, operation-for-operation the Python mirror.

    Left-associative additions match ``ranking.weighted_score``'s evaluation
    order so SQL and Python rounding coincide; the least/greatest pair is the
    clamp.
    """
    honour_norm = WorkerProfile.honour_score / 100.0
    reliability = (honour_counts.c.completed + 2.0) / (
        honour_counts.c.completed + honour_counts.c.no_shows + 4.0
    )
    experience = func.least(func.greatest(WorkerProfile.experience_years, 0), 10) / 10.0
    boost = case((WorkerProfile.jobs_completed < 3, 5.0), else_=0.0)
    raw = (
        35.0 * honour_norm
        + 25.0 * proximity_expr
        + 20.0 * reliability
        + 10.0 * _response_speed_expression()
        + 10.0 * experience
        + boost
    )
    return func.greatest(func.least(raw, 100.0), 0.0)


# ---------------------------------------------------------------------------
# Shared eligibility predicates
# ---------------------------------------------------------------------------


def _base_eligibility() -> list[Any]:
    """Mandatory candidate filters that never depend on a job (E12 + Prompt 11 §7)."""
    return [
        User.status == ACTIVE_ACCOUNT_STATUS,
        User.deleted_at.is_(None),
        User.adult_eligibility_status.in_(sorted(ADULT_ELIGIBLE_STATES)),
        WorkerProfile.deleted_at.is_(None),
        WorkerProfile.profile_completeness >= WORKER_PROFILE_COMPLETE,
        UserRoleAssignment.role == WORKER_ROLE,
        UserRoleAssignment.role_status == ACTIVE_ROLE_STATUS,
    ]


def _consent_predicates(role: str) -> list[Any]:
    """Latest consent row per required notice type is current (Prompt 05 gate).

    Bound to the exact ``(version, digest)`` values :func:`consent_is_current`
    enforces, and the "latest row" semantics mirror ``latest_consent``.
    """
    expectations = notice_expectations()
    predicates: list[Any] = []
    for notice_type in REQUIRED_NOTICE_TYPES:
        version, digest = expectations[notice_type]
        c = Consent.__table__.alias(f"consent_{notice_type}")
        newer = Consent.__table__.alias(f"consent_newer_{notice_type}")
        predicates.append(
            exists(
                select(1)
                .select_from(c)
                .where(
                    c.c.user_id == WorkerProfile.user_id,
                    c.c.role == role,
                    c.c.consent_type == notice_type,
                    c.c.granted.is_(True),
                    c.c.withdrawn_at.is_(None),
                    c.c.version == version,
                    c.c.content_sha256 == digest,
                    ~exists(
                        select(1)
                        .select_from(newer)
                        .where(
                            newer.c.user_id == c.c.user_id,
                            newer.c.role == role,
                            newer.c.consent_type == c.c.consent_type,
                            or_(
                                newer.c.created_at > c.c.created_at,
                                and_(
                                    newer.c.created_at == c.c.created_at,
                                    newer.c.id > c.c.id,
                                ),
                            ),
                        )
                    ),
                )
            )
        )
    return predicates


def _availability_predicate(now: dt.datetime) -> Any:
    from app.modules.users.availability import AVAILABILITY_TTL_SECONDS

    return and_(
        WorkerProfile.is_available.is_(True),
        WorkerProfile.available_updated_at.is_not(None),
        WorkerProfile.available_updated_at > now - dt.timedelta(seconds=AVAILABILITY_TTL_SECONDS),
    )


def _trade_predicate(trade_id: uuid.UUID) -> Any:
    """Exact active-trade match against any worker trade (no duplicates)."""
    return exists(
        select(1)
        .select_from(WorkerTrade)
        .join(Trade, Trade.id == WorkerTrade.trade_id)
        .where(
            WorkerTrade.worker_id == WorkerProfile.id,
            WorkerTrade.trade_id == trade_id,
            Trade.is_active.is_(True),
        )
    )


def _feed_not_started_predicate(jobs: Any, now: dt.datetime) -> Any:
    """The work-start gate for the feed, as one SQL predicate (D-11-15).

    ``first shift start`` is ``start_date`` + ``start_time`` interpreted in
    ``Asia/Kolkata``. Postgres has no zone-aware ``date + time`` operator, so the
    local wall-clock instant is built as a naive timestamp and compared against
    the UTC wall-clock value of ``now``; both sides are therefore the same
    instant expressed in different zones. SQL and
    :func:`app.modules.discovery.service.job_not_started` must agree, and a
    regression test asserts that parity on the same rows.
    """
    local_wall_clock = jobs.c.start_date + jobs.c.start_time
    now_wall_clock = now.astimezone(IST).replace(tzinfo=None)
    return local_wall_clock > now_wall_clock


def _blocks_predicate(actor_user_id: uuid.UUID) -> Any:
    """No active block in either direction (Part M6)."""
    ub = UserBlock.__table__.alias("ub")
    return ~exists(
        select(1)
        .select_from(ub)
        .where(
            ub.c.unblocked_at.is_(None),
            or_(
                and_(
                    ub.c.blocker_user_id == actor_user_id,
                    ub.c.subject_user_id == WorkerProfile.user_id,
                ),
                and_(
                    ub.c.blocker_user_id == WorkerProfile.user_id,
                    ub.c.subject_user_id == actor_user_id,
                ),
            ),
        )
    )


def _asked_predicate(job_id: uuid.UUID) -> Any:
    """A worker already asked for this job (any status) is never re-selected."""
    return ~exists(
        select(1)
        .select_from(JobRequest)
        .where(JobRequest.job_id == job_id, JobRequest.worker_id == WorkerProfile.user_id)
    )


def _blasted_predicate(job_id: uuid.UUID) -> Any:
    """A worker already sent this job's match blast is never re-selected."""
    return ~exists(
        select(1)
        .select_from(MatchBlast)
        .where(MatchBlast.job_id == job_id, MatchBlast.worker_id == WorkerProfile.user_id)
    )


def _interested_predicate(job_id: uuid.UUID) -> Any:
    """A worker already interested (ACTIVE/REQUESTED) is never re-selected."""
    return ~exists(
        select(1)
        .select_from(JobInterest)
        .where(
            JobInterest.job_id == job_id,
            JobInterest.worker_id == WorkerProfile.user_id,
            JobInterest.status.in_((INTEREST_ACTIVE, INTEREST_REQUESTED)),
        )
    )


def _booking_overlap_predicate(
    job_id: uuid.UUID,
    job_start_date: dt.date,
    job_end_date: dt.date,
    shift_ranges: list[tuple[dt.datetime, dt.datetime]],
) -> Any:
    """Exclude workers with an overlapping active reservation or assignment.

    Reservations are the authoritative per-shift exclusion mechanism (finite
    half-open ``tstzrange`` slots); active assignments exclude by their job's
    date span. Prompt 12 owns those rows — synthetic fixtures prove only this
    exclusion contract; no live booking integration is claimed.
    """
    reserved = exists(
        select(1)
        .select_from(BookingReservation)
        .where(
            BookingReservation.worker_id == WorkerProfile.user_id,
            BookingReservation.active.is_(True),
            or_(
                false(),
                *[
                    BookingReservation.slot.overlaps(func.tstzrange(start, end, "[)"))
                    for start, end in shift_ranges
                ],
            ),
        )
    )
    assigned_job = Job.__table__.alias("assigned_job")
    assigned = exists(
        select(1)
        .select_from(BookingAssignment)
        .join(
            assigned_job,
            and_(
                assigned_job.c.id == BookingAssignment.job_id,
                assigned_job.c.end_date >= job_start_date,
                assigned_job.c.start_date <= job_end_date,
            ),
        )
        .where(
            BookingAssignment.worker_id == WorkerProfile.user_id,
            BookingAssignment.status.in_(sorted(ACTIVE_ASSIGNMENT_STATES)),
            BookingAssignment.job_id != job_id,
        )
    )
    return and_(~reserved, ~assigned)


def _interest_exclusion_predicate(job_id: uuid.UUID, statuses: tuple[str, ...]) -> Any:
    return ~exists(
        select(1)
        .select_from(JobInterest)
        .where(
            JobInterest.job_id == job_id,
            JobInterest.worker_id == WorkerProfile.user_id,
            JobInterest.status.in_(statuses),
        )
    )


# ---------------------------------------------------------------------------
# Candidate queries
# ---------------------------------------------------------------------------


def _candidate_columns(honour_counts: Any, proximity_expr: Any, score_expr: Any) -> list[Any]:
    return [
        WorkerProfile.user_id.label("user_id"),
        WorkerProfile.id.label("profile_id"),
        WorkerProfile.full_name.label("full_name"),
        WorkerProfile.photo_file_id.label("photo_file_id"),
        WorkerProfile.district_id.label("district_id"),
        WorkerProfile.block_id.label("block_id"),
        WorkerProfile.pincode.label("pincode"),
        WorkerProfile.experience_years.label("experience_years"),
        WorkerProfile.honour_score.label("honour_score"),
        WorkerProfile.honour_label.label("honour_label"),
        WorkerProfile.jobs_completed.label("jobs_completed"),
        WorkerProfile.is_available.label("is_available"),
        WorkerProfile.available_updated_at.label("available_updated_at"),
        WorkerProfile.updated_at.label("updated_at"),
        WorkerProfile.avg_response_seconds.label("avg_response_seconds"),
        honour_counts.c.completed.label("rel_completed"),
        honour_counts.c.no_shows.label("rel_no_shows"),
        proximity_expr.label("proximity"),
        score_expr.label("score"),
    ]


def _row_from(raw: Any) -> CandidateRow:
    return CandidateRow(
        user_id=raw.user_id,
        profile_id=raw.profile_id,
        full_name=raw.full_name,
        photo_file_id=raw.photo_file_id,
        district_id=raw.district_id,
        block_id=raw.block_id,
        pincode=raw.pincode,
        experience_years=int(raw.experience_years),
        honour_score=int(raw.honour_score),
        honour_label=str(raw.honour_label),
        jobs_completed=int(raw.jobs_completed),
        is_available=bool(raw.is_available),
        available_updated_at=raw.available_updated_at,
        updated_at=raw.updated_at,
        avg_response_seconds=raw.avg_response_seconds,
        rel_completed=int(raw.rel_completed),
        rel_no_shows=int(raw.rel_no_shows),
        score=float(raw.score),
        proximity=float(raw.proximity),
    )


async def search_candidates(
    session: TransactionSession,
    *,
    actor_user_id: uuid.UUID,
    now: dt.datetime,
    anchor_block_id: uuid.UUID | None,
    anchor_district_id: uuid.UUID | None,
    anchor_pincode: str | None,
    trade_id: uuid.UUID | None,
    district_id: uuid.UUID | None,
    block_id: uuid.UUID | None,
    pincode: str | None,
    min_honour: int | None,
    available_only: bool,
    job_id: uuid.UUID | None = None,
    job_params: dict[str, Any] | None = None,
    cursor_keys: tuple[float, dt.datetime, uuid.UUID] | None = None,
    limit: int = 20,
    role_for_consents: str = WORKER_ROLE,
    only_user_id: uuid.UUID | None = None,
) -> list[CandidateRow]:
    """Directory/job-scoped candidate search: eligibility first, score second.

    ``available_only`` applies to *directory* search; job-scoped candidate sets
    (``job_params`` given) always require effective availability — an
    eligible-candidate result set never promises availability it cannot make.
    """
    honour_counts = _honour_counts(ranking.reliability_window_start(now), now)
    proximity_expr = _proximity_expression(anchor_block_id, anchor_district_id, anchor_pincode)
    score_expr = _score_expression(honour_counts, proximity_expr)

    predicates = [
        *_base_eligibility(),
        *_consent_predicates(role_for_consents),
        _blocks_predicate(actor_user_id),
    ]
    if only_user_id is not None:
        predicates.append(WorkerProfile.user_id == only_user_id)
    if job_params is not None:
        predicates.append(_availability_predicate(now))
        predicates.append(_trade_predicate(job_params["trade_id"]))
        predicates.append(_asked_predicate(job_id))  # type: ignore[arg-type]
        predicates.append(_blasted_predicate(job_id))  # type: ignore[arg-type]
        predicates.append(_interested_predicate(job_id))  # type: ignore[arg-type]
        predicates.append(
            _booking_overlap_predicate(
                job_id,  # type: ignore[arg-type]
                job_params["start_date"],
                job_params["end_date"],
                job_params["shift_ranges"],
            )
        )
    else:
        if available_only:
            predicates.append(_availability_predicate(now))
        if trade_id is not None:
            predicates.append(_trade_predicate(trade_id))
        if district_id is not None:
            predicates.append(WorkerProfile.district_id == district_id)
        if block_id is not None:
            predicates.append(WorkerProfile.block_id == block_id)
        if pincode is not None and len(pincode) == 6 and pincode.isdigit():
            predicates.append(WorkerProfile.pincode.op("~")(_PINCODE_RE))
            predicates.append(WorkerProfile.pincode == pincode)
        elif pincode is not None:
            predicates.append(literal(False))
        if min_honour is not None:
            predicates.append(WorkerProfile.honour_score >= min_honour)

    base = (
        select(*_candidate_columns(honour_counts, proximity_expr, score_expr))
        .select_from(WorkerProfile)
        .join(User, User.id == WorkerProfile.user_id)
        .join(
            UserRoleAssignment,
            UserRoleAssignment.user_id == WorkerProfile.user_id,
        )
        .outerjoin(honour_counts, true())
        .where(*predicates)
    ).subquery("candidates")

    stmt = select(base)
    if cursor_keys is not None:
        score_key, stamp_key, id_key = cursor_keys
        stmt = stmt.where(
            or_(
                base.c.score < score_key,
                and_(base.c.score == score_key, base.c.updated_at < stamp_key),
                and_(
                    base.c.score == score_key,
                    base.c.updated_at == stamp_key,
                    base.c.user_id > id_key,
                ),
            )
        )
    stmt = stmt.order_by(base.c.score.desc(), base.c.updated_at.desc(), base.c.user_id.asc()).limit(
        limit + 1
    )
    rows = (await session.execute(stmt)).all()
    return [_row_from(row) for row in rows]


async def blast_pool(
    session: TransactionSession,
    *,
    actor_user_id: uuid.UUID,
    now: dt.datetime,
    job: Job,
    shift_ranges: list[tuple[dt.datetime, dt.datetime]],
    pool_limit: int,
) -> list[CandidateRow]:
    """Bounded tiered candidate pool for one job (read-only pre-selection).

    Tier precedence (block, district, pincode) is the ordering authority;
    score orders within a tier. The authoritative eligibility/quota recheck
    happens again under the worker chain locks before any insertion.
    """
    honour_counts = _honour_counts(ranking.reliability_window_start(now), now)
    proximity_expr = _proximity_expression(job.block_id, job.district_id, job.pincode)
    score_expr = _score_expression(honour_counts, proximity_expr)
    tier_expr = _blast_tier_expression(job.block_id, job.district_id, job.pincode)

    predicates = [
        *_base_eligibility(),
        *_consent_predicates(WORKER_ROLE),
        _blocks_predicate(actor_user_id),
        _availability_predicate(now),
        _trade_predicate(job.trade_id),
        _asked_predicate(job.id),
        _blasted_predicate(job.id),
        _interested_predicate(job.id),
        _booking_overlap_predicate(job.id, job.start_date, job.end_date, shift_ranges),
        tier_expr.is_not(None),
    ]
    base = (
        select(
            *_candidate_columns(honour_counts, proximity_expr, score_expr),
            tier_expr.label("tier"),
        )
        .select_from(WorkerProfile)
        .join(User, User.id == WorkerProfile.user_id)
        .join(
            UserRoleAssignment,
            UserRoleAssignment.user_id == WorkerProfile.user_id,
        )
        .outerjoin(honour_counts, true())
        .where(*predicates)
    ).subquery("pool")
    tier_rank = case((base.c.tier == "block", 0), (base.c.tier == "district", 1), else_=2)
    stmt = (
        select(base)
        .order_by(
            tier_rank.asc(),
            base.c.score.desc(),
            base.c.updated_at.desc(),
            base.c.user_id.asc(),
        )
        .limit(pool_limit)
    )
    rows = (await session.execute(stmt)).all()
    return [_row_from(row) for row in rows]


async def feed_jobs(
    session: TransactionSession,
    *,
    worker_user_id: uuid.UUID,
    worker: WorkerProfile,
    now: dt.datetime,
    cursor_keys: tuple[dt.datetime, float, uuid.UUID] | None = None,
    limit: int = 20,
) -> list[FeedJobRow]:
    """Eligible visible jobs for one worker, recency then proximity, then id.

    Binding feed order: ``created_at DESC`` (recency), then the E12 proximity
    factor DESC, then ``id ASC`` — no invented feed-ranking weights.
    """
    jobs = Job.__table__.alias("feed_job")
    proximity_expr = _job_proximity_expression(jobs, worker)

    predicates = [
        jobs.c.status == "OPEN",
        jobs.c.is_hidden.is_(False),
        or_(jobs.c.visibility_expires_at.is_(None), jobs.c.visibility_expires_at > now),
        _feed_not_started_predicate(jobs, now),
        jobs.c.district_id == worker.district_id,
        exists(
            select(1)
            .select_from(WorkerTrade)
            .join(Trade, Trade.id == WorkerTrade.trade_id)
            .where(
                WorkerTrade.worker_id == worker.id,
                WorkerTrade.trade_id == jobs.c.trade_id,
                Trade.is_active.is_(True),
            )
        ),
        _blocks_predicate(worker_user_id),
        _interest_exclusion_predicate_for_job(jobs.c.id, worker_user_id),
        ~exists(
            select(1)
            .select_from(JobRequest)
            .where(
                JobRequest.job_id == jobs.c.id,
                JobRequest.worker_id == worker_user_id,
            )
        ),
    ]
    base = (
        select(
            jobs.c.id.label("job_id"),
            jobs.c.created_at.label("created_at"),
            proximity_expr.label("proximity"),
        ).where(*predicates)
    ).subquery("feed")
    stmt = select(base)
    if cursor_keys is not None:
        stamp_key, prox_key, id_key = cursor_keys
        stmt = stmt.where(
            or_(
                base.c.created_at < stamp_key,
                and_(base.c.created_at == stamp_key, base.c.proximity < prox_key),
                and_(
                    base.c.created_at == stamp_key,
                    base.c.proximity == prox_key,
                    base.c.job_id > id_key,
                ),
            )
        )
    stmt = stmt.order_by(
        base.c.created_at.desc(), base.c.proximity.desc(), base.c.job_id.asc()
    ).limit(limit + 1)
    rows = (await session.execute(stmt)).all()
    job_ids = [row.job_id for row in rows]
    job_rows: dict[uuid.UUID, Job] = {}
    if job_ids:
        orm_jobs = (await session.execute(select(Job).where(Job.id.in_(job_ids)))).scalars()
        job_rows = {job.id: job for job in orm_jobs}
    return [
        FeedJobRow(
            job_id=row.job_id,
            created_at=row.created_at,
            proximity=float(row.proximity),
            payload=job_rows[row.job_id],
        )
        for row in rows
        if row.job_id in job_rows
    ]


def _job_proximity_expression(jobs: Any, worker: WorkerProfile) -> Any:
    """E12 proximity of a job row against the reading worker's location."""
    block_ok = and_(jobs.c.block_id.is_not(None), jobs.c.block_id == worker.block_id)
    if worker.pincode is not None and len(worker.pincode) == 6 and worker.pincode.isdigit():
        pincode_ok = and_(jobs.c.pincode.op("~")(_PINCODE_RE), jobs.c.pincode == worker.pincode)
    else:
        pincode_ok = literal(False)
    district_ok = and_(jobs.c.district_id.is_not(None), jobs.c.district_id == worker.district_id)
    return case(
        (block_ok, ranking.PROXIMITY_BLOCK),
        (pincode_ok, ranking.PROXIMITY_PINCODE),
        (district_ok, ranking.PROXIMITY_DISTRICT),
        else_=ranking.PROXIMITY_OTHER,
    )


def _interest_exclusion_predicate_for_job(job_id_col: Any, worker_user_id: uuid.UUID) -> Any:
    """Feed exclusion: jobs the worker already asked for or holds an ACTIVE /
    REQUESTED interest in. WITHDRAWN interests re-qualify (U-9)."""
    ji = JobInterest.__table__.alias("feed_interest")
    return ~exists(
        select(1)
        .select_from(ji)
        .where(
            ji.c.job_id == job_id_col,
            ji.c.worker_id == worker_user_id,
            ji.c.status.in_((INTEREST_ACTIVE, INTEREST_REQUESTED)),
        )
    )


# ---------------------------------------------------------------------------
# Interest listing (employer)
# ---------------------------------------------------------------------------


async def interest_rows(
    session: TransactionSession,
    *,
    job: Job,
    now: dt.datetime,
    cursor_keys: tuple[float, dt.datetime, uuid.UUID] | None = None,
    limit: int = 20,
) -> list[tuple[Any, CandidateRow]]:
    """Interest rows of one job with their current job-anchored score.

    ACTIVE and REQUESTED interests are current expressions of interest;
    WITHDRAWN rows stay historical but are not presented as candidates. The
    score is recomputed from *current* data: a previously interested worker is
    described with their current effective availability, never the state at
    interest time.
    """
    honour_counts = _honour_counts(ranking.reliability_window_start(now), now)
    proximity_expr = _proximity_expression(job.block_id, job.district_id, job.pincode)
    score_expr = _score_expression(honour_counts, proximity_expr)
    ji = JobInterest.__table__.alias("interest")
    interest_status = ji.c.status.label("interest_status")
    interest_created = ji.c.created_at.label("interest_created_at")

    base = (
        select(
            interest_status,
            interest_created,
            *_candidate_columns(honour_counts, proximity_expr, score_expr),
        )
        .select_from(ji)
        .join(WorkerProfile, WorkerProfile.user_id == ji.c.worker_id)
        .join(User, User.id == WorkerProfile.user_id)
        .join(UserRoleAssignment, UserRoleAssignment.user_id == WorkerProfile.user_id)
        .outerjoin(honour_counts, true())
        .where(
            ji.c.job_id == job.id,
            ji.c.status.in_((INTEREST_ACTIVE, INTEREST_REQUESTED)),
            UserRoleAssignment.role == WORKER_ROLE,
        )
    ).subquery("interests")
    stmt = select(base)
    if cursor_keys is not None:
        score_key, stamp_key, id_key = cursor_keys
        stmt = stmt.where(
            or_(
                base.c.score < score_key,
                and_(base.c.score == score_key, base.c.updated_at < stamp_key),
                and_(
                    base.c.score == score_key,
                    base.c.updated_at == stamp_key,
                    base.c.user_id > id_key,
                ),
            )
        )
    stmt = stmt.order_by(base.c.score.desc(), base.c.updated_at.desc(), base.c.user_id.asc()).limit(
        limit + 1
    )
    rows = (await session.execute(stmt)).all()
    return [(row, _row_from(row)) for row in rows]


# ---------------------------------------------------------------------------
# Quota accounting and batch windows (durable, PostgreSQL-authoritative)
# ---------------------------------------------------------------------------


async def count_blasts_in_window(
    session: TransactionSession, *, worker_user_id: uuid.UUID, start: dt.datetime, end: dt.datetime
) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(MatchBlast)
            .where(
                MatchBlast.worker_id == worker_user_id,
                MatchBlast.sent_at >= start,
                MatchBlast.sent_at < end,
            )
        )
        or 0
    )


async def count_interest_activations_in_window(
    session: TransactionSession, *, worker_user_id: uuid.UUID, start: dt.datetime, end: dt.datetime
) -> int:
    """Activation *occurrences* (not current rows) in ``[start, end)``.

    Withdrawal never refunds quota; reactivation may consume a new occurrence;
    idempotent replay and duplicate ACTIVE submissions create no event and
    therefore no occurrence.
    """
    return int(
        await session.scalar(
            select(func.count())
            .select_from(JobInterestEvent)
            .where(
                JobInterestEvent.worker_id == worker_user_id,
                JobInterestEvent.to_status == INTEREST_ACTIVE,
                or_(
                    JobInterestEvent.from_status.is_(None),
                    JobInterestEvent.from_status == INTEREST_WITHDRAWN,
                ),
                JobInterestEvent.created_at >= start,
                JobInterestEvent.created_at < end,
            )
        )
        or 0
    )


async def window_activation_events(
    session: TransactionSession, *, job_id: uuid.UUID, start: dt.datetime, end: dt.datetime
) -> list[JobInterestEvent]:
    """Activation occurrences of one half-open window, chronological."""
    return list(
        (
            await session.execute(
                select(JobInterestEvent)
                .where(
                    JobInterestEvent.job_id == job_id,
                    JobInterestEvent.to_status == INTEREST_ACTIVE,
                    or_(
                        JobInterestEvent.from_status.is_(None),
                        JobInterestEvent.from_status == INTEREST_WITHDRAWN,
                    ),
                    JobInterestEvent.created_at >= start,
                    JobInterestEvent.created_at < end,
                )
                .order_by(JobInterestEvent.created_at, JobInterestEvent.id)
            )
        ).scalars()
    )


# ---------------------------------------------------------------------------
# Row locks (documented Prompt 11 order)
# ---------------------------------------------------------------------------


async def lock_worker_chain(
    session: TransactionSession, user_id: uuid.UUID
) -> tuple[User | None, UserRoleAssignment | None, WorkerProfile | None]:
    """Lock ``users`` -> ``user_roles`` -> ``worker_profiles`` for one worker.

    The full chain is locked because every mutable eligibility field lives in
    one of these three rows: quota serialization on ``worker_profiles`` alone
    would not coordinate a concurrent account suspension or role change.
    Multiple worker chains are always acquired in ascending user-id order.
    """
    user = cast(
        User | None,
        await session.scalar(select(User).where(User.id == user_id).with_for_update()),
    )
    role = cast(
        UserRoleAssignment | None,
        await session.scalar(
            select(UserRoleAssignment)
            .where(
                UserRoleAssignment.user_id == user_id,
                UserRoleAssignment.role == WORKER_ROLE,
            )
            .with_for_update()
        ),
    )
    profile = cast(
        WorkerProfile | None,
        await session.scalar(
            select(WorkerProfile).where(WorkerProfile.user_id == user_id).with_for_update()
        ),
    )
    return user, role, profile


async def lock_job(session: TransactionSession, job_id: uuid.UUID) -> Job | None:
    return cast(
        Job | None,
        await session.scalar(select(Job).where(Job.id == job_id).with_for_update()),
    )


async def lock_employer_chain(
    session: TransactionSession, user_id: uuid.UUID
) -> tuple[User | None, UserRoleAssignment | None, EmployerProfile | None]:
    """The Prompt 10 authority chain: ``users`` -> ``user_roles`` -> ``employer_profiles``."""
    user = cast(
        User | None,
        await session.scalar(select(User).where(User.id == user_id).with_for_update()),
    )
    role = cast(
        UserRoleAssignment | None,
        await session.scalar(
            select(UserRoleAssignment)
            .where(
                UserRoleAssignment.user_id == user_id,
                UserRoleAssignment.role == "employer",
            )
            .with_for_update()
        ),
    )
    profile = cast(
        EmployerProfile | None,
        await session.scalar(
            select(EmployerProfile).where(EmployerProfile.user_id == user_id).with_for_update()
        ),
    )
    return user, role, profile


async def interest_for(
    session: TransactionSession, *, job_id: uuid.UUID, worker_user_id: uuid.UUID
) -> JobInterest | None:
    return cast(
        JobInterest | None,
        await session.scalar(
            select(JobInterest)
            .where(JobInterest.job_id == job_id, JobInterest.worker_id == worker_user_id)
            .with_for_update()
        ),
    )


async def count_blast_recipients(session: TransactionSession, job_id: uuid.UUID) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(MatchBlast).where(MatchBlast.job_id == job_id)
        )
        or 0
    )


async def area_names(
    session: TransactionSession,
    *,
    district_id: uuid.UUID | None,
    block_id: uuid.UUID | None,
    state_id: uuid.UUID | None = None,
) -> dict[str, str]:
    """Localized display names for the candidate area projection."""
    from app.db.models.reference import Block, District, State

    names: dict[str, str] = {}
    if district_id is not None:
        name = await session.scalar(select(District.name_en).where(District.id == district_id))
        if name:
            names["district"] = name
    if block_id is not None:
        name = await session.scalar(select(Block.name_en).where(Block.id == block_id))
        if name:
            names["block"] = name
    if state_id is not None:
        name = await session.scalar(select(State.name_en).where(State.id == state_id))
        if name:
            names["state"] = name
    return names


async def trade_rows_for(
    session: TransactionSession, worker_profile_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[tuple[uuid.UUID, str | None, bool]]]:
    """Active trade associations per worker profile (one query, no N+1)."""
    if not worker_profile_ids:
        return {}
    rows = (
        await session.execute(
            select(
                WorkerTrade.worker_id,
                WorkerTrade.trade_id,
                Trade.name_en,
                WorkerTrade.is_primary,
            )
            .join(Trade, Trade.id == WorkerTrade.trade_id)
            .where(WorkerTrade.worker_id.in_(worker_profile_ids), Trade.is_active.is_(True))
            .order_by(WorkerTrade.worker_id, WorkerTrade.is_primary.desc(), Trade.name_en)
        )
    ).all()
    result: dict[uuid.UUID, list[tuple[uuid.UUID, str | None, bool]]] = {}
    for worker_id, trade_id, name, is_primary in rows:
        result.setdefault(worker_id, []).append((trade_id, name, bool(is_primary)))
    return result


async def current_interest(
    session: TransactionSession, *, job_id: uuid.UUID, worker_user_id: uuid.UUID
) -> JobInterest | None:
    return cast(
        JobInterest | None,
        await session.scalar(
            select(JobInterest).where(
                JobInterest.job_id == job_id, JobInterest.worker_id == worker_user_id
            )
        ),
    )


async def matching_action_exists(session: TransactionSession, job_id: uuid.UUID) -> bool:
    """Whether any MATCH_BLAST occurrence exists for this job (any state)."""
    from app.db.models.trust_ops import ScheduledAction

    return bool(
        await session.scalar(
            select(ScheduledAction.id)
            .where(
                ScheduledAction.action_type == "MATCH_BLAST",
                ScheduledAction.entity_id == job_id,
            )
            .limit(1)
        )
    )


async def legacy_open_jobs(session: TransactionSession, *, limit: int) -> list[Job]:
    """Oldest-first OPEN jobs for the bounded, explicitly authorized reconciliation."""
    return list(
        (
            await session.execute(
                select(Job)
                .where(Job.status == "OPEN", Job.is_hidden.is_(False))
                .order_by(Job.created_at.asc(), Job.id.asc())
                .limit(limit)
            )
        ).scalars()
    )


async def worker_profile_by_user(
    session: TransactionSession, user_id: uuid.UUID
) -> WorkerProfile | None:
    return cast(
        WorkerProfile | None,
        await session.scalar(select(WorkerProfile).where(WorkerProfile.user_id == user_id)),
    )


async def job_row(session: TransactionSession, job_id: uuid.UUID) -> Job | None:
    return cast(Job | None, await session.scalar(select(Job).where(Job.id == job_id)))


__all__ = [
    "CandidateRow",
    "FeedJobRow",
    "area_names",
    "blast_pool",
    "count_blast_recipients",
    "count_blasts_in_window",
    "count_interest_activations_in_window",
    "current_interest",
    "feed_jobs",
    "interest_for",
    "interest_rows",
    "job_row",
    "legacy_open_jobs",
    "lock_employer_chain",
    "lock_job",
    "lock_worker_chain",
    "matching_action_exists",
    "search_candidates",
    "trade_rows_for",
    "window_activation_events",
    "worker_profile_by_user",
]
