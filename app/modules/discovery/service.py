"""Discovery and matching business logic (Prompt 11, Parts E12/M6/G4).

One service for the six discovery endpoints and the three Mode A handler
cores. Router → service → repository throughout: every eligibility filter is a
SQL predicate, candidate scoring is the single binding expression mirrored by
:mod:`app.modules.discovery.ranking`, and matching never creates Honour
findings. Lock order for matching mutations (§23): employer chain (``users`` →
``user_roles`` → ``employer_profiles``), the job row, then candidate worker
chains in ascending user-id order; the scheduled-action fence is the last lock
taken (D-09-02). Interest postings lock the job row first, then the worker
chain; availability refreshes lock only the worker chain.

Quotas are enforced from durable rows inside the same locks that serialize the
mutations (the ``worker_profiles`` row of the worker chain), so two concurrent
submissions from one worker serialize without any cross-user lock and can
never both consume the last occurrence.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Protocol

from sqlalchemy import select

from app.core.clock import Clock
from app.core.errors import Conflict, Forbidden, NotFound, ValidationFailed
from app.core.uow import TransactionSession
from app.db.models.identity import EmployerProfile, User, UserRoleAssignment, WorkerProfile
from app.db.models.jobs import Job, JobInterest, JobInterestEvent, MatchBlast
from app.db.models.trust_ops import OutboxEvent
from app.modules.discovery import eligibility, masking, ranking, repository
from app.modules.discovery.repository import CandidateRow, FeedJobRow
from app.modules.jobs import repository as job_repository
from app.modules.jobs.masking import Audience as JobAudience
from app.modules.jobs.masking import project as project_job
from app.modules.jobs.service import authorize_employer
from app.modules.users.availability import effective_available
from app.modules.users.service import consent_is_current

# ---------------------------------------------------------------------------
# Contract constants
# ---------------------------------------------------------------------------

MATCH_BLAST = "MATCH_BLAST"
MATCH_BLAST_ENTITY = "job"
INTEREST_BATCH_SUMMARY = "INTEREST_BATCH_SUMMARY"
INTEREST_WINDOW_ENTITY = "interest_window"
WORKER_AVAILABILITY_ENTITY = "worker_availability"

#: One generation per job (Prompt 11 §23): the same identity is asserted at
#: creation and reused for the bounded legacy reconciliation, so a job can
#: never be blasted twice.
MATCH_BLAST_GENERATION = 1

#: Approved batching policy (U-10): half-open ten-minute windows.
INTEREST_BATCH_WINDOW_SECONDS = 600
#: The first three distinct workers in a window alert individually.
INDIVIDUAL_ALERT_LIMIT = 3

#: Legacy reconciliation run bound (owner-approved plan).
LEGACY_RECONCILIATION_LIMIT = 20

#: Outbox event types (the notification catalogue maps them 1:1).
EVENT_MATCH_BLAST = "match_blast.new_job"
EVENT_INTEREST_RECEIVED = "interest.received"
EVENT_INTEREST_BATCH = "interest.batch_summary"

#: Interest status vocabulary (Part E7 / the ``InterestStatus`` enum).
INTEREST_ACTIVE = "ACTIVE"
INTEREST_WITHDRAWN = "WITHDRAWN"
INTEREST_REQUESTED = "REQUESTED"

#: Blast delivery channel recorded with each durable selection.
BLAST_CHANNEL = "in_app"

#: Durable business-settings keys read by this module.
WORKER_BROWSE_KEY = "WORKER_BROWSE_ENABLED"
MATCH_BLAST_SIZE_KEY = "MATCH_BLAST_SIZE"
MATCH_BLAST_DAILY_KEY = "MATCH_BLASTS_PER_WORKER_PER_DAY"
INTEREST_DAILY_KEY = "INTERESTS_PER_WORKER_PER_DAY"


class SettingsReader(Protocol):
    """The typed business-settings service (``SettingsService.get``)."""

    async def get(self, key: str) -> Any: ...


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class FeatureDisabled(Forbidden):
    """The requested surface belongs to a feature flag that is currently off.

    A structured refusal (never a 404 or a silent empty page) so operators and
    clients can distinguish "not enabled" from "not allowed".
    """

    code = "FEATURE_DISABLED"
    message_code = "error.feature_disabled"
    default_message = "This feature is currently disabled."


class WorkerNotEligible(Forbidden):
    """The acting worker is not currently eligible for this marketplace action."""

    code = "FORBIDDEN"
    message_code = "error.forbidden"
    default_message = "You do not have permission to perform this action."


class JobNotAvailable(Conflict):
    """The job is not currently eligible for the requested discovery action."""

    code = "CONFLICT"
    message_code = "error.conflict"
    default_message = "The request conflicts with the current state."


# ---------------------------------------------------------------------------
# Shared policy helpers
# ---------------------------------------------------------------------------


def first_shift_start(job: Job) -> dt.datetime:
    """The authoritative employment-local instant the job's work begins.

    A job stores ``start_date`` + ``start_time`` in ``Asia/Kolkata`` (Part D3);
    the single instant those two fields denote is the first shift start. This is
    the same derivation :func:`shift_ranges_for` uses for the first day, so the
    "has work begun?" test and the booking-overlap test can never disagree.
    """
    from app.modules.jobs.service import IST

    return dt.datetime.combine(job.start_date, job.start_time, tzinfo=IST)


def job_not_started(job: Job, *, now: dt.datetime) -> bool:
    """Whether the job's work has not yet begun, compared as an instant.

    The binding rule is the Prompt 10 creation contract
    (``JobService._require_not_started``): a job is rejected only when its first
    shift has already begun in employment-local time. Discovery therefore asks
    the same question of the same instant, which keeps a job created for a later
    shift *today* legitimately discoverable for the rest of the day. Start-date
    expiry (Part E2) runs at the following local midnight and is a separate,
    later boundary.
    """
    return now < first_shift_start(job).astimezone(dt.UTC)


def job_interest_eligible(job: Job, *, now: dt.datetime) -> tuple[bool, str | None]:
    """Whether a job is eligible for interest and visible matching (E8 set).

    ``status``/``is_hidden``/``visibility_expires_at`` are the Part E8 state
    gates; ``job_not_started`` is the work-start gate. There is deliberately no
    extra "future calendar date" rule: such a rule would hide an OPEN job whose
    first shift is still ahead today, which is an unapproved employment
    restriction (D-11-15).
    """
    if job.status != "OPEN":
        return False, "job_not_open"
    if job.is_hidden:
        return False, "job_hidden"
    if job.visibility_expires_at is not None and job.visibility_expires_at <= now:
        return False, "job_visibility_expired"
    if not job_not_started(job, now=now):
        return False, "job_already_started"
    return True, None


def _ist_window(now: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    return eligibility.ist_day_window(now)


def shift_ranges_for(job: Job) -> list[tuple[dt.datetime, dt.datetime]]:
    """Half-open UTC ``tstzrange`` bounds for every employment day of the job."""
    from app.modules.jobs.service import IST

    ranges: list[tuple[dt.datetime, dt.datetime]] = []
    day = job.start_date
    while day <= job.end_date:
        start_local = dt.datetime.combine(day, job.start_time, tzinfo=IST)
        end_local = dt.datetime.combine(day, job.shift_end_time, tzinfo=IST)
        if end_local <= start_local:  # defensive: the schema enforces the order
            end_local = start_local
        ranges.append((start_local.astimezone(dt.UTC), end_local.astimezone(dt.UTC)))
        day += dt.timedelta(days=1)
    return ranges


def batch_windows(
    events: list[JobInterestEvent],
) -> list[tuple[dt.datetime, list[JobInterestEvent]]]:
    """Group activation occurrences into half-open ``[t0, t0+600s)`` windows.

    The walk is implicit history clustering: a window starts at its first
    activation and holds every later activation strictly before ``t0+600s``;
    the next activation begins the next window. Deterministic and replay-safe.
    """
    windows: list[tuple[dt.datetime, list[JobInterestEvent]]] = []
    for event in events:
        if windows and event.created_at < windows[-1][0] + dt.timedelta(
            seconds=INTEREST_BATCH_WINDOW_SECONDS
        ):
            windows[-1][1].append(event)
        else:
            windows.append((event.created_at, [event]))
    return windows


def window_identity(job_id: uuid.UUID, window_start: dt.datetime) -> uuid.UUID:
    """Deterministic per-window entity id (stable across replay)."""
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"mokama:interest_window:{job_id}:{window_start.isoformat()}",
    )


def match_blast_logical_key(job_id: uuid.UUID) -> str:
    """The canonical durable blast identity ``MATCH_BLAST:job:{job_id}:v1``."""
    from app.modules.scheduler.service import business_logical_key

    return business_logical_key(MATCH_BLAST, MATCH_BLAST_ENTITY, job_id, MATCH_BLAST_GENERATION)


async def trigger_match_blast(session: TransactionSession, *, job: Job, now: dt.datetime) -> None:
    """The atomic creation trigger: one durable ``MATCH_BLAST`` per job.

    Shared by ``POST /jobs`` (immediate, at publication) and the explicitly
    authorized legacy reconciliation. The canonical identity makes a
    duplicated create signal idempotent: a second assertion can never produce
    a second blast generation.
    """
    from app.modules.scheduler import service as scheduler

    await scheduler.schedule(
        session,
        action_type=MATCH_BLAST,
        entity_type=MATCH_BLAST_ENTITY,
        entity_id=job.id,
        run_at=now,
        payload={
            "job_id": str(job.id),
            "job_created_at": job.created_at.isoformat(),
        },
        generation=MATCH_BLAST_GENERATION,
    )


def search_filters(
    *,
    admin: bool,
    job_id: uuid.UUID | None,
    trade_id: uuid.UUID | None,
    district_id: uuid.UUID | None,
    block_id: uuid.UUID | None,
    pincode: str | None,
    min_honour: int | None,
    available_only: bool,
) -> dict[str, Any]:
    """Canonical cursor binding for candidate searches."""
    return {
        "purpose": (
            "admin_worker_search"
            if admin
            else ("job_candidates" if job_id is not None else "worker_search")
        ),
        "role": "admin" if admin else "employer",
        "job_id": str(job_id) if job_id else "*",
        "trade_id": str(trade_id) if trade_id else "*",
        "district_id": str(district_id) if district_id else "*",
        "block_id": str(block_id) if block_id else "*",
        "pincode": pincode or "*",
        "min_honour": min_honour if min_honour is not None else "*",
        "available_only": bool(available_only),
    }


def feed_filters(worker_user_id: uuid.UUID) -> dict[str, Any]:
    return {"purpose": "job_feed", "role": "worker", "worker": str(worker_user_id)}


def interests_filters(job_id: uuid.UUID) -> dict[str, Any]:
    return {"purpose": "job_interests", "role": "employer", "job_id": str(job_id)}


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class DiscoveryService:
    def __init__(
        self,
        sessions: Any,
        clock: Clock,
        settings_reader: SettingsReader,
    ) -> None:
        self.sessions = sessions
        self.clock = clock
        self.settings = settings_reader

    # -- settings ---------------------------------------------------------
    async def _int_setting(self, key: str) -> int:
        return int(await self.settings.get(key))

    async def _bool_setting(self, key: str) -> bool:
        return bool(await self.settings.get(key))

    # -- gates and authority ---------------------------------------------
    async def _require_browse(self) -> None:
        """WORKER_BROWSE_ENABLED gate for the worker feed and new interest."""
        if not await self._bool_setting(WORKER_BROWSE_KEY):
            raise FeatureDisabled(
                details={
                    "reason": "worker_browse_disabled",
                    "setting": WORKER_BROWSE_KEY,
                }
            )

    @staticmethod
    def _worker_eligible(user: Any, role: Any, profile: WorkerProfile | None) -> bool:
        """The non-raising form of the authority check (selection loops)."""
        try:
            DiscoveryService._assert_worker_eligible(user, role, profile)
        except WorkerNotEligible:
            return False
        return True

    @staticmethod
    def _assert_worker_eligible(user: Any, role: Any, profile: WorkerProfile | None) -> None:
        if (
            user is None
            or user.deleted_at is not None
            or user.status != eligibility.ACTIVE_ACCOUNT_STATUS
        ):
            raise WorkerNotEligible(details={"reason": "account_unavailable"})
        if user.adult_eligibility_status not in sorted(eligibility.ADULT_ELIGIBLE_STATES):
            raise WorkerNotEligible(details={"reason": "adult_eligibility_required"})
        if role is None or role.role_status != eligibility.ACTIVE_ROLE_STATUS:
            raise WorkerNotEligible(details={"reason": "worker_role_not_active"})
        if (
            profile is None
            or profile.deleted_at is not None
            or int(profile.profile_completeness) < eligibility.WORKER_PROFILE_COMPLETE
        ):
            raise WorkerNotEligible(details={"reason": "worker_profile_incomplete"})

    async def _consents_current(self, session: TransactionSession, user_id: uuid.UUID) -> bool:
        """The non-raising consent check for selection loops."""
        try:
            await self._require_consents_worker(session, user_id)
        except WorkerNotEligible:
            return False
        return True

    async def _require_consents_worker(
        self, session: TransactionSession, user_id: uuid.UUID
    ) -> None:
        for notice_type in eligibility.REQUIRED_NOTICE_TYPES:
            row = await job_repository.latest_consent(
                session, user_id=user_id, consent_type=notice_type, role="worker"
            )
            if not consent_is_current(row, notice_type):
                raise WorkerNotEligible(details={"reason": "consent_required"})

    async def _require_worker(
        self, session: TransactionSession, user_id: uuid.UUID
    ) -> WorkerProfile:
        """Read live worker eligibility (read-only views and feed)."""
        user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        role = (
            await session.execute(
                select(UserRoleAssignment).where(
                    UserRoleAssignment.user_id == user_id,
                    UserRoleAssignment.role == eligibility.WORKER_ROLE,
                )
            )
        ).scalar_one_or_none()
        profile = await repository.worker_profile_by_user(session, user_id)
        self._assert_worker_eligible(user, role, profile)
        assert profile is not None
        await self._require_consents_worker(session, user_id)
        return profile

    async def _lock_worker(
        self, session: TransactionSession, user_id: uuid.UUID
    ) -> tuple[Any, Any, WorkerProfile]:
        """Lock the worker chain and assert eligibility (mutations)."""
        user, role, profile = await repository.lock_worker_chain(session, user_id)
        self._assert_worker_eligible(user, role, profile)
        assert profile is not None
        return user, role, profile

    # -- candidate decoration ---------------------------------------------
    async def _decorate(
        self,
        session: TransactionSession,
        rows: list[CandidateRow],
        *,
        now: dt.datetime,
    ) -> dict[uuid.UUID, dict[str, Any]]:
        areas: dict[uuid.UUID, dict[str, str]] = {}
        for row in rows:
            areas[row.user_id] = await repository.area_names(
                session, district_id=row.district_id, block_id=row.block_id
            )
        trades = await repository.trade_rows_for(session, [row.profile_id for row in rows])
        return {
            row.user_id: masking.candidate_public(
                row,
                area=areas.get(row.user_id, {}),
                trades=trades.get(row.profile_id, []),
                now=now,
            )
            for row in rows
        }

    @staticmethod
    def _breakdown(row: CandidateRow) -> dict[str, Any]:
        """Admin-only score breakdown (never returned to ordinary users)."""
        return ranking.breakdown(
            honour_score=row.honour_score,
            proximity=row.proximity,
            completed=row.rel_completed,
            no_shows=row.rel_no_shows,
            avg_response_seconds=row.avg_response_seconds,
            experience_years=row.experience_years,
            jobs_completed=row.jobs_completed,
        ).as_dict()

    # -- queries ----------------------------------------------------------
    async def search(
        self,
        session: TransactionSession,
        *,
        actor_user_id: uuid.UUID,
        job_id: uuid.UUID | None,
        trade_id: uuid.UUID | None,
        district_id: uuid.UUID | None,
        block_id: uuid.UUID | None,
        pincode: str | None,
        min_honour: int | None,
        available_only: bool,
        admin: bool,
        cursor_keys: tuple[float, dt.datetime, uuid.UUID] | None,
        limit: int,
        now: dt.datetime,
    ) -> dict[str, Any]:
        """Employer (or admin mirror) candidate search: eligibility first.

        Anchor resolution (U-3): job-scoped searches anchor on the job's
        location; general employer searches anchor on explicit filters, then
        the employer's own profile location; the admin mirror anchors on
        explicit filters only.
        """
        job_params: dict[str, Any] | None = None
        anchor_block = block_id
        anchor_district = district_id
        anchor_pincode = pincode
        if not admin:
            await authorize_employer(session, actor_user_id)
        if job_id is not None and not admin:
            job = await repository.job_row(session, job_id)
            if job is None:
                raise NotFound()
            eligible, reason = job_interest_eligible(job, now=now)
            if not eligible:
                raise JobNotAvailable(details={"reason": reason})
            job_params = {
                "trade_id": job.trade_id,
                "start_date": job.start_date,
                "end_date": job.end_date,
                "shift_ranges": shift_ranges_for(job),
            }
            # Job-scoped discovery anchors on the job's location (U-3).
            anchor_block = job.block_id
            anchor_district = job.district_id
            anchor_pincode = job.pincode
        elif (
            not admin
            and anchor_block is None
            and anchor_district is None
            and anchor_pincode is None
        ):
            profile = (
                await session.execute(
                    select(EmployerProfile).where(EmployerProfile.user_id == actor_user_id)
                )
            ).scalar_one_or_none()
            if profile is not None:
                anchor_block = profile.block_id
                anchor_district = profile.district_id
                anchor_pincode = profile.pincode

        rows = await repository.search_candidates(
            session,
            actor_user_id=actor_user_id,
            now=now,
            anchor_block_id=anchor_block,
            anchor_district_id=anchor_district,
            anchor_pincode=anchor_pincode,
            trade_id=trade_id,
            district_id=district_id,
            block_id=block_id,
            pincode=pincode,
            min_honour=min_honour,
            available_only=available_only,
            job_id=job_id,
            job_params=job_params,
            cursor_keys=cursor_keys,
            limit=limit + 1,
        )
        has_more = len(rows) > limit
        page = rows[:limit]
        decorated = await self._decorate(session, page, now=now)
        items = [
            (
                {
                    "candidate": decorated[row.user_id],
                    **({"score_breakdown": self._breakdown(row)} if admin else {}),
                },
                (row.score, row.updated_at, row.user_id),
            )
            for row in page
        ]
        return {"items": items, "has_more": has_more}

    async def feed(
        self,
        session: TransactionSession,
        *,
        worker_user_id: uuid.UUID,
        cursor_keys: tuple[dt.datetime, float, uuid.UUID] | None,
        limit: int,
        now: dt.datetime,
    ) -> dict[str, Any]:
        """The district-restricted worker feed, gated by WORKER_BROWSE_ENABLED."""
        await self._require_browse()
        worker = await self._require_worker(session, worker_user_id)
        rows: list[FeedJobRow] = await repository.feed_jobs(
            session,
            worker_user_id=worker_user_id,
            worker=worker,
            now=now,
            cursor_keys=cursor_keys,
            limit=limit + 1,
        )
        has_more = len(rows) > limit
        page = rows[:limit]
        items = []
        for row in page:
            names = await job_repository.area_names(session, job=row.payload)
            projection = project_job(row.payload, audience=JobAudience.OTHER, names=names, now=now)
            items.append(
                (
                    {"item": projection, "proximity": row.proximity},
                    (row.created_at, row.proximity, row.job_id),
                )
            )
        return {"items": items, "has_more": has_more}

    async def job_interests(
        self,
        session: TransactionSession,
        *,
        actor_user_id: uuid.UUID,
        job_id: uuid.UUID,
        cursor_keys: tuple[float, dt.datetime, uuid.UUID] | None,
        limit: int,
        now: dt.datetime,
    ) -> dict[str, Any]:
        """Employer view of one job's current interests (owner-only, 404 else)."""
        await authorize_employer(session, actor_user_id)
        job = await repository.job_row(session, job_id)
        if job is None or job.employer_id != actor_user_id:
            # Unavailable and unauthorized are the same 404 (jobs convention).
            raise NotFound()
        pairs = await repository.interest_rows(
            session, job=job, now=now, cursor_keys=cursor_keys, limit=limit + 1
        )
        has_more = len(pairs) > limit
        page = pairs[:limit]
        decorated = await self._decorate(session, [row for _, row in page], now=now)
        items = []
        for raw, row in page:
            currently_eligible = await self._eligible_now(
                session,
                actor_user_id=actor_user_id,
                worker_user_id=row.user_id,
                job=job,
                now=now,
            )
            items.append(
                (
                    {
                        "interest": {
                            "status": str(raw.interest_status),
                            "created_at": raw.interest_created_at.isoformat(),
                        },
                        "candidate": decorated[row.user_id],
                        "currently_eligible": currently_eligible,
                    },
                    (row.score, row.updated_at, row.user_id),
                )
            )
        return {"items": items, "has_more": has_more}

    async def _eligible_now(
        self,
        session: TransactionSession,
        *,
        actor_user_id: uuid.UUID,
        worker_user_id: uuid.UUID,
        job: Job,
        now: dt.datetime,
    ) -> bool:
        """Whether this worker would currently pass candidate eligibility.

        Distinguishes *expressed* interest (the historical row) from *current*
        eligibility (live state), without ever fabricating history.
        """
        rows = await repository.search_candidates(
            session,
            actor_user_id=actor_user_id,
            now=now,
            anchor_block_id=job.block_id,
            anchor_district_id=job.district_id,
            anchor_pincode=job.pincode,
            trade_id=None,
            district_id=None,
            block_id=None,
            pincode=None,
            min_honour=None,
            available_only=False,
            cursor_keys=None,
            limit=2,
            only_user_id=worker_user_id,
        )
        return bool(rows)

    # -- mutations ---------------------------------------------------------
    async def express_interest(
        self,
        session: TransactionSession,
        *,
        worker_user_id: uuid.UUID,
        job_id: uuid.UUID,
        now: dt.datetime,
    ) -> dict[str, Any]:
        """POST one interest: durable row + append-only occurrence + intents.

        Lock order (§23): the job row first, then the worker chain. The daily
        quota counts *activation occurrences* (``None→ACTIVE`` or
        ``WITHDRAWN→ACTIVE``) from ``job_interest_events`` — withdrawal never
        refunds and replay never consumes. Notification batching (U-10): the
        first three distinct activations in a window publish individual
        ``interest_received`` intents; a fourth schedules one durable
        ``INTEREST_BATCH_SUMMARY`` for the window end; later in-window events
        add nothing.
        """
        await self._require_browse()
        job = await repository.lock_job(session, job_id)
        if job is None:
            raise NotFound()
        eligible, reason = job_interest_eligible(job, now=now)
        if not eligible:
            raise JobNotAvailable(details={"reason": reason})
        _, _, worker = await self._lock_worker(session, worker_user_id)
        await self._require_consents_worker(session, worker_user_id)

        existing = await repository.interest_for(
            session, job_id=job_id, worker_user_id=worker_user_id
        )
        if existing is not None and existing.status == INTEREST_ACTIVE:
            # Idempotent re-post: no event row and no quota occurrence.
            return self._interest_ack(job, worker, status=INTEREST_ACTIVE, now=now)

        day_start, day_end = _ist_window(now)
        occurrences = await repository.count_interest_activations_in_window(
            session, worker_user_id=worker_user_id, start=day_start, end=day_end
        )
        limit = await self._int_setting(INTEREST_DAILY_KEY)
        if occurrences >= limit:
            raise ValidationFailed(
                details={
                    "reason": "interest_daily_quota_reached",
                    "limit": limit,
                    "window": {
                        "start": day_start.isoformat(),
                        "end": day_end.isoformat(),
                    },
                }
            )

        from_status = INTEREST_WITHDRAWN if existing is not None else None
        if existing is None:
            session.raw.add(
                JobInterest(
                    job_id=job_id,
                    worker_id=worker_user_id,
                    status=INTEREST_ACTIVE,
                    created_at=now,
                    updated_at=now,
                )
            )
        else:
            existing.status = INTEREST_ACTIVE
            existing.updated_at = now
        occurrence = JobInterestEvent(
            job_id=job_id,
            worker_id=worker_user_id,
            from_status=from_status,
            to_status=INTEREST_ACTIVE,
            created_at=now,
        )
        session.raw.add(occurrence)
        await session.flush()
        await self._apply_interest_batching(session, job=job, occurrence=occurrence, now=now)
        return self._interest_ack(job, worker, status=INTEREST_ACTIVE, now=now)

    async def withdraw_interest(
        self,
        session: TransactionSession,
        *,
        worker_user_id: uuid.UUID,
        job_id: uuid.UUID,
        now: dt.datetime,
    ) -> dict[str, Any]:
        """DELETE one interest. Always available — even when browsing is off."""
        job = await repository.lock_job(session, job_id)
        if job is None:
            raise NotFound()
        _, _, worker = await self._lock_worker(session, worker_user_id)
        existing = await repository.interest_for(
            session, job_id=job_id, worker_user_id=worker_user_id
        )
        if existing is None:
            raise NotFound(details={"reason": "no_interest_recorded"})
        if existing.status != INTEREST_WITHDRAWN:
            session.raw.add(
                JobInterestEvent(
                    job_id=job_id,
                    worker_id=worker_user_id,
                    from_status=existing.status,
                    to_status=INTEREST_WITHDRAWN,
                    created_at=now,
                )
            )
            existing.status = INTEREST_WITHDRAWN
            existing.updated_at = now
        return self._interest_ack(job, worker, status=INTEREST_WITHDRAWN, now=now)

    def _interest_ack(
        self, job: Job, worker: WorkerProfile, *, status: str, now: dt.datetime
    ) -> dict[str, Any]:
        return {
            "job_id": str(job.id),
            "status": status,
            "is_available": effective_available(
                is_available=worker.is_available,
                available_updated_at=worker.available_updated_at,
                now=now,
            ),
        }

    # -- batching ----------------------------------------------------------
    async def _apply_interest_batching(
        self,
        session: TransactionSession,
        *,
        job: Job,
        occurrence: JobInterestEvent,
        now: dt.datetime,
    ) -> None:
        """Publish individual intents and schedule the window summary (U-10).

        ``occurrence`` is the activation this call is publishing, passed in
        explicitly rather than inferred from row order. Window rows share the
        transaction's clock reading, and the tie-break on ``id`` is a random
        UUID, so "the last row" is not reliably the row just written — inferring
        it would alert the wrong worker and collide on the outbox event key
        (D-11-16).
        """
        start_floor = now - dt.timedelta(seconds=INTEREST_BATCH_WINDOW_SECONDS)
        recent = await repository.window_activation_events(
            session,
            job_id=job.id,
            start=start_floor,
            end=now + dt.timedelta(seconds=1),
        )
        windows = batch_windows(recent)
        if not windows:
            return
        window_start, events = windows[-1]
        current = occurrence
        # Positional arrival rank is *not* used: rows written by one transaction
        # share its clock reading and tie-break on a random UUID, so "index of
        # this worker in the ordered list" is arbitrary and could emit a fourth
        # individual alert while never scheduling the summary (D-11-16).
        # Arrivals are serialized by the job row lock, so the honest, wholly
        # order-independent rank is "how many *other* distinct workers have
        # already activated in this window, plus one".
        if sum(1 for event in events if event.worker_id == current.worker_id) > 1:
            # Same-window reactivation: quota may consume, but the employer has
            # already been alerted about this worker in this window.
            return
        rank = len({event.worker_id for event in events} - {current.worker_id}) + 1
        if rank <= INDIVIDUAL_ALERT_LIMIT:
            epoch = int(window_start.timestamp())
            session.raw.add(
                OutboxEvent(
                    event_key=f"{EVENT_INTEREST_RECEIVED}:{job.id}:{current.worker_id}:{epoch}",
                    event_type=EVENT_INTEREST_RECEIVED,
                    aggregate_type="job_interest",
                    aggregate_id=job.id,
                    payload={"user_id": str(job.employer_id), "job_id": str(job.id)},
                    next_attempt_at=now,
                )
            )
        elif rank == INDIVIDUAL_ALERT_LIMIT + 1:
            window_end = window_start + dt.timedelta(seconds=INTEREST_BATCH_WINDOW_SECONDS)
            await self._schedule_batch_summary(
                session, job=job, window_start=window_start, window_end=window_end
            )

    async def _schedule_batch_summary(
        self,
        session: TransactionSession,
        *,
        job: Job,
        window_start: dt.datetime,
        window_end: dt.datetime,
    ) -> None:
        """Idempotently schedule the window's one durable summary."""
        from app.modules.scheduler import service as scheduler

        await scheduler.schedule(
            session,
            action_type=INTEREST_BATCH_SUMMARY,
            entity_type=INTEREST_WINDOW_ENTITY,
            entity_id=window_identity(job.id, window_start),
            run_at=window_end,
            payload={
                "job_id": str(job.id),
                "window_start": window_start.isoformat(),
                "window_end": window_end.isoformat(),
            },
            generation=MATCH_BLAST_GENERATION,
        )

    # -- handler cores (Mode A) --------------------------------------------
    async def execute_match_blast(
        self,
        session: TransactionSession,
        *,
        job_id: uuid.UUID,
        job_created_at: dt.datetime,
        now: dt.datetime,
        fence: Any,
        settings: SettingsReader | None = None,
    ) -> dict[str, Any]:
        """The ``MATCH_BLAST`` core: lock, fence, revalidate, select, persist.

        Selection is deterministic (tier precedence first, then score DESC,
        ``updated_at`` DESC, user id ASC). The bounded pool (at most
        ``MATCH_BLAST_SIZE x 5`` examined candidates) is locked as worker
        chains in ascending user-id order *before* the fence; revalidation
        under those locks skips cap-reached candidates and backfills, so the
        durable selections are exactly what the locks authorize. Insertion
        order equals selection order and recipients are distinct.
        """
        settings_reader: Any = settings if settings is not None else self.settings

        async def _setting(key: str) -> int:
            if settings_reader is None:
                from app.modules.reference.settings_registry import BY_KEY

                return int(BY_KEY[key].default)
            return int(await settings_reader.get(key))

        blast_size = await _setting(MATCH_BLAST_SIZE_KEY)
        daily_cap = await _setting(MATCH_BLAST_DAILY_KEY)

        # Employer chain first (Prompt 10 contract), then the job row.
        job = await repository.job_row(session, job_id)
        if job is None:
            return {"noop": "job_missing"}
        try:
            await authorize_employer(session, job.employer_id)
        except Forbidden:
            return {"noop": "employer_not_eligible"}
        locked_job = await repository.lock_job(session, job_id)
        assert locked_job is not None
        job = locked_job

        eligible, reason = job_interest_eligible(job, now=now)
        if not eligible:
            return {"noop": reason or "job_not_eligible"}
        if job.created_at != job_created_at:
            return {"noop": "job_anchor_mismatch"}

        pool = await repository.blast_pool(
            session,
            actor_user_id=job.employer_id,
            now=now,
            job=job,
            shift_ranges=shift_ranges_for(job),
            pool_limit=blast_size * 5,
        )
        # Lock every pool chain in ascending user-id order (§23), then fence.
        ordered_ids = sorted({row.user_id for row in pool})
        locked: dict[uuid.UUID, tuple[Any, Any, WorkerProfile | None]] = {}
        for worker_id in ordered_ids:
            locked[worker_id] = await repository.lock_worker_chain(session, worker_id)
        await fence()

        selected: list[tuple[CandidateRow, str]] = []
        for row in pool:
            if len(selected) >= blast_size:
                break
            user, role, profile = locked[row.user_id]
            if not self._worker_eligible(user, role, profile):
                continue
            # Consent lapse under the lock: skip without failing the blast.
            if not await self._consents_current(session, row.user_id):
                continue
            if not effective_available(
                is_available=bool(profile is not None and profile.is_available),
                available_updated_at=profile.available_updated_at if profile else None,
                now=now,
            ):
                continue
            day_start, day_end = _ist_window(now)
            sent = await repository.count_blasts_in_window(
                session, worker_user_id=row.user_id, start=day_start, end=day_end
            )
            if sent >= daily_cap:
                continue
            tier = eligibility.blast_tier(
                worker_block_id=profile.block_id if profile else None,
                worker_district_id=profile.district_id if profile else None,
                worker_pincode=profile.pincode if profile else None,
                anchor_block_id=job.block_id,
                anchor_district_id=job.district_id,
                anchor_pincode=job.pincode,
            )
            if tier is None:
                continue
            selected.append((row, tier))

        for row, tier in selected:
            session.raw.add(
                MatchBlast(
                    job_id=job.id,
                    worker_id=row.user_id,
                    tier=tier,
                    channel=BLAST_CHANNEL,
                    sent_at=now,
                )
            )
            session.raw.add(
                OutboxEvent(
                    event_key=f"{EVENT_MATCH_BLAST}:{job.id}:{row.user_id}",
                    event_type=EVENT_MATCH_BLAST,
                    aggregate_type="match_blast",
                    aggregate_id=job.id,
                    payload={"user_id": str(row.user_id), "job_id": str(job.id)},
                    next_attempt_at=now,
                )
            )
        return {
            "job_id": str(job.id),
            "selected": [str(row.user_id) for row, _ in selected],
            "tiers": {str(row.user_id): tier for row, tier in selected},
            "examined": len(pool),
        }

    async def execute_availability_expire(
        self,
        session: TransactionSession,
        *,
        worker_user_id: uuid.UUID,
        worker_profile_id: uuid.UUID,
        refresh_anchor: dt.datetime,
        deadline: dt.datetime,
        now: dt.datetime,
        fence: Any,
    ) -> dict[str, Any]:
        """The ``AVAILABILITY_EXPIRE`` core: clear only the stale flag.

        The generation's anchor must still be the worker's current refresh
        anchor: any refresh superseded this generation (the newer generation
        owns the expiry), so a stale claim is a safe no-op. No Honour event is
        ever created here, and unrelated profile fields are preserved.
        """
        _, role, profile = await repository.lock_worker_chain(session, worker_user_id)
        await fence()
        if profile is None or profile.id != worker_profile_id:
            return {"noop": "worker_profile_mismatch"}
        if role is None or role.role_status != eligibility.ACTIVE_ROLE_STATUS:
            return {"noop": "worker_role_not_active"}
        if profile.available_updated_at != refresh_anchor:
            return {"noop": "anchor_refreshed"}
        if not profile.is_available:
            return {"noop": "already_unavailable"}
        if now < deadline:
            return {"noop": "deadline_not_reached"}
        profile.is_available = False
        return {
            "worker_profile_id": str(worker_profile_id),
            "expired_at": now.isoformat(),
        }

    async def execute_interest_batch(
        self,
        session: TransactionSession,
        *,
        job_id: uuid.UUID,
        window_start: dt.datetime,
        window_end: dt.datetime,
        now: dt.datetime,
        fence: Any,
    ) -> dict[str, Any]:
        """The ``INTEREST_BATCH_SUMMARY`` core: one summary per closed window.

        Count = distinct worker activations in the half-open window beyond the
        three individually alerted; ``0`` is an explicit no-op. A job that is no
        longer ``OPEN`` must not receive an obsolete alert.
        """
        job = await repository.lock_job(session, job_id)
        await fence()
        if job is None:
            return {"noop": "job_missing"}
        if job.status != "OPEN":
            return {"noop": "job_not_open"}
        events = await repository.window_activation_events(
            session, job_id=job_id, start=window_start, end=window_end
        )
        distinct = {event.worker_id for event in events}
        count = max(0, len(distinct) - INDIVIDUAL_ALERT_LIMIT)
        if count == 0:
            return {"noop": "nothing_beyond_individual_alerts"}
        epoch = int(window_start.timestamp())
        session.raw.add(
            OutboxEvent(
                event_key=f"{EVENT_INTEREST_BATCH}:{job_id}:{epoch}",
                event_type=EVENT_INTEREST_BATCH,
                aggregate_type="job_interest",
                aggregate_id=job_id,
                payload={
                    "user_id": str(job.employer_id),
                    "job_id": str(job_id),
                    "count": count,
                },
                next_attempt_at=now,
            )
        )
        return {
            "job_id": str(job_id),
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "count": count,
        }

    # -- operator: bounded legacy reconciliation ---------------------------
    async def run_legacy_reconciliation(
        self, session: TransactionSession, *, now: dt.datetime
    ) -> dict[str, Any]:
        """Schedule ``MATCH_BLAST`` for at most 20 untouched legacy jobs.

        Explicitly authorized runs only (no startup backfill, no public
        endpoint): oldest-first, the same durable identity as automatic
        creation, the real ``created_at`` (never backfilled), no fabricated
        history and no quota resets.
        """
        jobs = await repository.legacy_open_jobs(session, limit=LEGACY_RECONCILIATION_LIMIT)
        scheduled: list[str] = []
        skipped: list[str] = []
        for job in jobs:
            if await repository.matching_action_exists(session, job.id):
                skipped.append(str(job.id))
                continue
            await trigger_match_blast(session, job=job, now=now)
            scheduled.append(str(job.id))
        return {
            "scheduled": scheduled,
            "skipped": skipped,
            "limit": LEGACY_RECONCILIATION_LIMIT,
        }


__all__ = [
    "BLAST_CHANNEL",
    "EVENT_INTEREST_BATCH",
    "EVENT_INTEREST_RECEIVED",
    "EVENT_MATCH_BLAST",
    "INDIVIDUAL_ALERT_LIMIT",
    "INTEREST_ACTIVE",
    "INTEREST_BATCH_SUMMARY",
    "INTEREST_BATCH_WINDOW_SECONDS",
    "INTEREST_REQUESTED",
    "INTEREST_WINDOW_ENTITY",
    "INTEREST_WITHDRAWN",
    "LEGACY_RECONCILIATION_LIMIT",
    "MATCH_BLAST",
    "MATCH_BLAST_ENTITY",
    "MATCH_BLAST_GENERATION",
    "WORKER_AVAILABILITY_ENTITY",
    "DiscoveryService",
    "FeatureDisabled",
    "JobNotAvailable",
    "WorkerNotEligible",
    "batch_windows",
    "job_interest_eligible",
    "match_blast_logical_key",
    "shift_ranges_for",
    "trigger_match_blast",
    "window_identity",
]
