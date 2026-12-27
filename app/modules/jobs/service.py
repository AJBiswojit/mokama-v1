"""Employer job management: create, read, list, edit and cancel (Prompt 10).

Layering: this module holds the business rules; :mod:`app.modules.jobs.repository`
holds the SQL and :mod:`app.modules.jobs.router` the HTTP boundary. Transaction
ownership follows Part C3 and Prompt 09: a service entry point either accepts the
caller-owned ``TransactionSession`` (HTTP idempotency context, scheduler handler)
or owns exactly one :class:`UnitOfWork`, and never commits inside the operation.

Approved state edges (see :mod:`app.modules.jobs.state`)::

    (none) -> OPEN      create
    OPEN   -> OPEN      authorized edit
    OPEN   -> CANCELLED employer cancellation (no commitments)
    OPEN   -> EXPIRED   JOB_EXPIRE handler

Eligibility reuses Prompt 04/05 mechanisms — no second verification system:

* authenticated, unrevoked session (Prompt 04 dependency),
* ``user_roles.role='employer'`` with ``role_status='active'``,
* a complete approved ``employer_profiles`` row,
* adult eligibility established on the account,
* active, non-deleted, non-suspended account,
* live consent for the notice versions the review gate requires,
* a valid active geography chain on the profile.

Every mutable part of that authority is re-read **inside** the mutation
transaction under row locks, so a suspension that commits concurrently cannot
race an authorized-looking job write.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from app.core.clock import Clock
from app.core.errors import (
    Conflict,
    Forbidden,
    InvalidStateTransition,
    NotFound,
    ValidationFailed,
)
from app.core.uow import TransactionSession
from app.db.models.enums import JobStatus
from app.db.models.jobs import Job, JobStatusEvent
from app.db.models.trust_ops import OutboxEvent
from app.modules.jobs import masking
from app.modules.jobs import repository as repo
from app.modules.jobs.schemas import JobCancel, JobCreate, JobPatch
from app.modules.jobs.state import (
    CANCELLED,
    OPEN,
    JobActorKind,
    Transition,
    edge_for,
    occurrence_key,
)
from app.modules.payments.cancellation import cancel_with_settlement

#: Employment-local timezone for dates, shifts and the expiry deadline.
IST: ZoneInfo = ZoneInfo("Asia/Kolkata")

#: Values the Prompt 05 review gate requires for an employer role.
REQUIRED_NOTICE_TYPES: tuple[str, ...] = ("terms", "privacy_notice")

#: The one scheduler action Prompt 10 owns and activates.
JOB_EXPIRE = "JOB_EXPIRE"
JOB_ENTITY = "job"

#: Durable business-settings keys read by this module.
MAX_SPAN_KEY = "MAX_JOB_SPAN_DAYS"
WAGE_SANITY_KEY = "WAGE_SANITY_MAX_PAISE_PER_DAY"
IDLE_DAYS_KEY = "JOB_IDLE_EXPIRY_DAYS"

HOURS_IN_DAY = 24


class SettingsReader(Protocol):
    """The typed business-settings service (``SettingsService.get``)."""

    async def get(self, key: str) -> Any: ...


class SchedulerService(Protocol):
    """The subset of Prompt 09's service used here (no second scheduler)."""

    async def schedule(self, session: TransactionSession, **kwargs: Any) -> Any: ...


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated actor, already established by Prompt 04."""

    user_id: uuid.UUID
    session_id: uuid.UUID


# ---------------------------------------------------------------------------
# Expiry deadline: one implementation, used by creation, edit and the handler
# ---------------------------------------------------------------------------


def start_date_deadline(start_date: dt.date) -> dt.datetime:
    """The following local midnight, in UTC.

    "End of the start date" is the *exclusive* next midnight, not an
    approximate ``23:59:59`` instant: a job that must start on the 20th is
    expired once the 20th is over, i.e. at ``2026-12-21T00:00+05:30``. That is
    an exact boundary and matches the half-open convention used for work slots.
    """
    following = dt.datetime.combine(start_date + dt.timedelta(days=1), dt.time(0, 0), tzinfo=IST)
    return following.astimezone(dt.UTC)


def idle_deadline(
    *, created_at: dt.datetime, last_activity_at: dt.datetime | None, idle_days: int
) -> dt.datetime:
    """``last qualifying activity + idle interval``.

    ``last_activity_at`` is authoritative when present. A row without it (legacy
    jobs, written before this column existed) has no authoritative activity
    history, so creation is used — the only honest timestamp available. That can
    only make expiry *earlier* than an invented refresh would, and never
    fabricates activity.
    """
    anchor = last_activity_at or created_at
    return anchor + dt.timedelta(days=idle_days)


def expiry_deadline(
    *,
    start_date: dt.date,
    created_at: dt.datetime,
    last_activity_at: dt.datetime | None,
    idle_days: int,
) -> dt.datetime:
    """``earlier of`` the start-date deadline and the idle deadline (binding)."""
    return min(
        start_date_deadline(start_date),
        idle_deadline(
            created_at=created_at, last_activity_at=last_activity_at, idle_days=idle_days
        ),
    )


# ---------------------------------------------------------------------------
# Errors that are part of this module's contract
# ---------------------------------------------------------------------------


class EmployerNotEligible(Forbidden):
    """The caller cannot act as an employer right now (safe, non-enumerating)."""

    code = "FORBIDDEN"
    message_code = "error.forbidden"
    default_message = "You do not have permission to perform this action."


class JobConflict(Conflict):
    """A commitment or concurrency fact makes the requested change unsafe."""

    code = "CONFLICT"
    message_code = "error.conflict"
    default_message = "The request conflicts with the current state."


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class JobService:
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

    # -- authority --------------------------------------------------------
    async def _authorize_employer(self, session: TransactionSession, user_id: uuid.UUID) -> Any:
        """Re-read and lock live employer authority inside the transaction.

        Delegates to the module-level :func:`authorize_employer`, the single
        implementation shared with the Prompt 11 discovery module (there is no
        second employer verification system).
        """
        return await authorize_employer(session, user_id)

    async def _require_consents(self, session: TransactionSession, user_id: uuid.UUID) -> None:
        """Require current consent for the notice versions the review gate used.

        Delegates to the module-level :func:`require_consents` (Prompt 05 rule
        verbatim via :func:`consent_is_current`), shared with discovery.
        """
        await require_consents(session, user_id)

    # -- validation -------------------------------------------------------
    async def _validate_terms(
        self,
        session: TransactionSession,
        *,
        values: dict[str, Any],
        previous: Job | None,
    ) -> dict[str, Any]:
        """Validate and normalize the mutable business terms of one job.

        Returns the concrete column values (``days_count`` derived, shift and
        dates checked against configuration bounds). Nothing is rounded: an
        out-of-bounds wage is rejected, never trimmed.
        """
        trade = await repo.active_trade(session, values["trade_id"])
        if trade is None:
            raise ValidationFailed(details={"reason": "inactive_or_unknown_trade"})
        chain = await repo.location_chain(
            session,
            state_id=values["state_id"],
            district_id=values["district_id"],
            block_id=values["block_id"],
        )
        if chain is None:
            raise ValidationFailed(details={"reason": "invalid_location_chain"})

        start_date: dt.date = values["start_date"]
        end_date: dt.date = values["end_date"]
        if end_date < start_date:
            raise ValidationFailed(details={"reason": "employment_dates_unordered"})
        span_days = (end_date - start_date).days + 1
        max_span = await self._int_setting(MAX_SPAN_KEY)
        if span_days > max_span:
            raise ValidationFailed(
                details={"reason": "job_span_exceeds_maximum", "max_days": max_span}
            )

        start_time: dt.time = values["start_time"]
        shift_end: dt.time = values["shift_end_time"]
        if shift_end <= start_time:
            raise ValidationFailed(details={"reason": "overnight_shift_not_supported"})

        if previous is None:
            self._require_not_started(start_date, start_time)

        job_type = values["job_type"]
        normalized: dict[str, Any] = {
            "trade_id": values["trade_id"],
            "state_id": values["state_id"],
            "district_id": values["district_id"],
            "block_id": values["block_id"],
            "start_date": start_date,
            "end_date": end_date,
            "start_time": start_time,
            "shift_end_time": shift_end,
            "job_type": job_type,
        }
        if job_type == "per_day":
            wage = values["wage_per_day_paise"]
            sanity = await self._int_setting(WAGE_SANITY_KEY)
            if wage is None or wage <= 0:
                raise ValidationFailed(details={"reason": "wage_required"})
            if wage > sanity:
                raise ValidationFailed(
                    details={"reason": "wage_exceeds_sanity_cap", "max_paise": sanity}
                )
            normalized.update(
                {
                    "wage_per_day_paise": wage,
                    "days_count": span_days,
                    "rate_per_hour_paise": None,
                    "max_hours": None,
                }
            )
        else:
            rate = values["rate_per_hour_paise"]
            max_hours = values["max_hours"]
            if rate is None or rate <= 0 or max_hours is None or max_hours <= 0:
                raise ValidationFailed(details={"reason": "hourly_terms_required"})
            shift_seconds = _shift_seconds(start_time, shift_end)
            if int(max_hours * 3600) > shift_seconds:
                raise ValidationFailed(details={"reason": "max_hours_exceeds_shift"})
            # Maximum payable wage = rate x max_hours, compared exactly against
            # the same daily sanity bound. No new hourly cap key is introduced,
            # and nothing is rounded down to pass the check.
            if max_hours * rate > await self._int_setting(WAGE_SANITY_KEY):
                raise ValidationFailed(details={"reason": "hourly_wage_exceeds_sanity_cap"})
            normalized.update(
                {
                    "rate_per_hour_paise": rate,
                    "max_hours": max_hours,
                    "wage_per_day_paise": None,
                    "days_count": None,
                }
            )
        return normalized

    def _require_not_started(self, start_date: dt.date, start_time: dt.time) -> None:
        """Reject a job whose first shift has already begun, in local time.

        Compared in ``Asia/Kolkata`` and not in server-local time: the shift is
        an employment-local fact.
        """
        now_local = self.clock.now().astimezone(IST)
        # Calendar order first: a start date before today is the more specific
        # rejection, and its shift necessarily also lies in the past.
        if start_date < now_local.date():
            raise ValidationFailed(details={"reason": "date_in_past"})
        first_shift = dt.datetime.combine(start_date, start_time, tzinfo=IST)
        if now_local >= first_shift:
            raise ValidationFailed(details={"reason": "job_already_started"})

    # -- transitions ------------------------------------------------------
    async def _record_transition(
        self,
        session: TransactionSession,
        *,
        job: Job,
        transition: Transition,
        actor_kind: JobActorKind,
        actor_id: uuid.UUID | None,
        discriminator: str,
        reason: str,
        meta: dict[str, Any] | None,
        now: dt.datetime,
        from_status: str | None = None,
    ) -> bool:
        """Write one append-only history row; ``False`` when it already exists.

        ``from_status`` is the state the row is *leaving*. It is passed
        explicitly because callers apply the new state to the ORM object before
        writing history: deriving the edge from ``job.status`` afterwards would
        ask for ``CANCELLED -> CANCELLED`` and be (correctly) refused.
        """
        current = (
            from_status
            if from_status is not None
            else (job.status if transition is not Transition.CREATE else None)
        )
        edge = edge_for(transition, current)
        event = JobStatusEvent(
            job_id=job.id,
            from_status=edge.from_status,
            to_status=edge.to_status,
            actor_type=actor_kind.value,
            actor_id=actor_id,
            reason=reason,
            meta=meta,
            occurrence_key=occurrence_key(transition, job.id, discriminator),
            created_at=now,
        )
        return await repo.add_status_event(session, event)

    # -- scheduling -------------------------------------------------------
    async def _schedule_expiry(
        self,
        session: TransactionSession,
        *,
        job: Job,
        idle_days: int,
        now: dt.datetime,
        generation: int = 1,
    ) -> dt.datetime:
        """Create (or idempotently re-assert) the mandatory ``JOB_EXPIRE`` action.

        ``generation`` is only raised when an authorized deadline change has to
        follow a cancelled in-flight generation (see :meth:`_supersede_expiry`);
        the durable generation number is never reused.
        """
        from app.modules.scheduler import service as scheduler

        due = expiry_deadline(
            start_date=job.start_date,
            created_at=job.created_at,
            last_activity_at=job.last_activity_at,
            idle_days=idle_days,
        )
        payload = {
            "job_id": str(job.id),
            "start_date": job.start_date.isoformat(),
            "deadline": due.isoformat(),
            "activity_anchor": (job.last_activity_at or job.created_at).isoformat(),
        }
        await scheduler.schedule(
            session,
            action_type=JOB_EXPIRE,
            entity_type=JOB_ENTITY,
            entity_id=job.id,
            run_at=due,
            payload=payload,
            generation=generation,
        )
        return due

    async def _supersede_expiry(
        self,
        session: TransactionSession,
        *,
        job: Job,
        idle_days: int,
        now: dt.datetime,
    ) -> dt.datetime:
        """Authorized deadline change: new generation, old identity preserved."""
        from app.modules.scheduler import service as scheduler

        due = expiry_deadline(
            start_date=job.start_date,
            created_at=job.created_at,
            last_activity_at=job.last_activity_at,
            idle_days=idle_days,
        )
        payload = {
            "job_id": str(job.id),
            "start_date": job.start_date.isoformat(),
            "deadline": due.isoformat(),
            "activity_anchor": (job.last_activity_at or job.created_at).isoformat(),
        }
        latest = await self._latest_expiry(session, job.id)
        if latest is not None and latest.status == "running":
            # The current generation is already claimed by a worker, and only a
            # *pending* action can be superseded. Cancel it and schedule the
            # authorized next generation in this same transaction: the worker's
            # fence then rejects its stale claim (it never commits a business
            # write), and the job is left with exactly one live deadline rather
            # than none. The alternative - returning early - would strand an
            # OPEN job with no expiry timer at all.
            await scheduler.cancel(
                session,
                action_type=JOB_EXPIRE,
                entity_id=job.id,
                reason="job_terms_edited",
                now=now,
            )
            await session.flush()
            await self._schedule_expiry(
                session,
                job=job,
                idle_days=idle_days,
                now=now,
                generation=int(latest.generation) + 1,
            )
            return due
        try:
            await scheduler.supersede(
                session,
                action_type=JOB_EXPIRE,
                entity_id=job.id,
                run_at=due,
                payload=payload,
                reason="job_terms_edited",
                now=now,
            )
        except scheduler.InvalidActionStateError:
            # No pending action to supersede (it already completed or was
            # cancelled): schedule the current generation afresh rather than
            # silently leaving the job without a deadline.
            await self._schedule_expiry(session, job=job, idle_days=idle_days, now=now)
        return due

    async def _latest_expiry(self, session: TransactionSession, job_id: uuid.UUID) -> Any:
        """The newest ``JOB_EXPIRE`` row for a job, in any lifecycle state."""
        from sqlalchemy import select

        from app.db.models.trust_ops import ScheduledAction

        return (
            await session.raw.execute(
                select(ScheduledAction)
                .where(
                    ScheduledAction.action_type == JOB_EXPIRE,
                    ScheduledAction.entity_id == job_id,
                )
                .order_by(ScheduledAction.generation.desc(), ScheduledAction.id)
                .limit(1)
            )
        ).scalar_one_or_none()

    # -- create -----------------------------------------------------------
    async def create(
        self,
        session: TransactionSession,
        *,
        principal: Principal,
        body: JobCreate,
    ) -> dict[str, Any]:
        """Publish a new job (``OPEN``) with history and its expiry action.

        The job row, its creation history, the employer counter and the
        mandatory ``JOB_EXPIRE`` action commit together or not at all: a failure
        anywhere rolls the whole unit of work back, so there is no published job
        without its deadline and no counter bump without a job.
        """
        now = self.clock.now()
        profile = await self._authorize_employer(session, principal.user_id)
        terms = await self._validate_terms(session, values=_create_values(body), previous=None)
        idle_days = await self._int_setting(IDLE_DAYS_KEY)
        code = await repo.next_job_code(session, ist_year=now.astimezone(IST).year)

        job = Job(
            code=code,
            employer_id=principal.user_id,
            employer_profile_id=profile.id,
            title=body.title,
            description=body.description,
            time_zone="Asia/Kolkata",
            address_text=body.address_text,
            pincode=body.pincode,
            workers_needed=1,
            status=OPEN,
            funding_plan=body.funding_plan,
            is_hidden=False,
            version=1,
            created_at=now,
            updated_at=now,
            # Creation is the first qualifying activity; the idle deadline is
            # measured from here until a substantive edit refreshes it.
            last_activity_at=now,
            **terms,
        )
        await repo.add_job(session, job)
        await session.flush()

        await self._record_transition(
            session,
            job=job,
            transition=Transition.CREATE,
            actor_kind=JobActorKind.EMPLOYER,
            actor_id=principal.user_id,
            discriminator=f"v{job.version}",
            reason="job.created",
            meta=_creation_meta(job, source="employer_api"),
            now=now,
        )
        profile.jobs_posted = int(profile.jobs_posted) + 1
        due = await self._schedule_expiry(session, job=job, idle_days=idle_days, now=now)
        # Prompt 11: the atomic match-blast trigger. Same transaction as the
        # job, its history, the counter and JOB_EXPIRE; the canonical durable
        # identity MATCH_BLAST:job:{job_id}:v1 makes a duplicated create signal
        # idempotent. External contract of POST /jobs is otherwise unchanged.
        from app.modules.discovery.service import trigger_match_blast

        await trigger_match_blast(session, job=job, now=now)
        return {
            "job": masking.project(job, audience=masking.Audience.OWNER, now=now),
            "expires_at": due.isoformat(),
        }

    # -- read -------------------------------------------------------------
    async def detail(
        self, session: TransactionSession, *, principal: Principal, job_id: uuid.UUID
    ) -> dict[str, Any]:
        """Role-aware job detail. Unavailable records are indistinguishable."""
        job = await repo.job(session, job_id)
        if job is None:
            raise NotFound()
        audience = await self._audience(session, job=job, user_id=principal.user_id)
        if audience is None:
            raise NotFound()
        names = await repo.area_names(session, job=job)
        return masking.project(job, audience=audience, names=names, now=self.clock.now())

    async def _audience(
        self, session: TransactionSession, *, job: Job, user_id: uuid.UUID
    ) -> masking.Audience | None:
        """Resolve the reader's relationship to a job from authoritative rows.

        Booked-party status is derived from the assignment relationship, never
        from the job status or a client assertion. Prompt 10 creates no
        assignment, so today this resolves to owner, or to a worker-role reader.
        Employers and non-participants get nothing: an employer must not read a
        competitor's listing, and a hidden job is owner-only.
        """
        if job.employer_id == user_id:
            return masking.Audience.OWNER
        if job.is_hidden:
            return None
        assigned = await repo.assigned_worker(session, job.id)
        if assigned is not None:
            return masking.Audience.WORKER if assigned == user_id else None
        if not await repo.has_role(session, user_id=user_id, role="worker"):
            return None
        return masking.Audience.WORKER

    async def listing(
        self,
        session: TransactionSession,
        *,
        principal: Principal,
        statuses: tuple[str, ...] | None,
        before: tuple[dt.datetime, uuid.UUID] | None,
        limit: int,
    ) -> list[Job]:
        """The caller's own jobs only; employer identity comes from the session."""
        return await repo.employer_jobs(
            session,
            employer_id=principal.user_id,
            statuses=statuses,
            before=before,
            limit=limit,
        )

    # -- edit -------------------------------------------------------------
    async def edit(
        self,
        session: TransactionSession,
        *,
        principal: Principal,
        job_id: uuid.UUID,
        body: JobPatch,
    ) -> dict[str, Any]:
        """Authorized edit of an ``OPEN`` job that has no commitment yet."""
        now = self.clock.now()
        await self._authorize_employer(session, principal.user_id)
        job = await self._owned_job(session, job_id=job_id, user_id=principal.user_id)
        if job.status != OPEN:
            raise InvalidStateTransition(
                details={"reason": "job_not_open", "current_status": job.status}
            )
        if int(job.version) != int(body.expected_version):
            raise JobConflict(
                details={
                    "reason": "version_conflict",
                    "expected_version": body.expected_version,
                    "current_version": int(job.version),
                }
            )
        await self._require_no_commitment(session, job_id, for_edit=True)

        changes = _patch_values(body.model_dump(exclude_unset=True), job)
        if not changes:
            # A no-op must not manufacture history, bump the version or extend
            # the inactivity clock.
            return {
                "job": masking.project(job, audience=masking.Audience.OWNER, now=now),
                "changed_fields": [],
            }
        merged = _merge_terms(job, changes)
        terms = await self._validate_terms(session, values=merged, previous=job)
        substantive = _substantive(terms, job)

        for field, value in terms.items():
            setattr(job, field, value)
        if "title" in changes:
            job.title = changes["title"]
        if "description" in changes:
            job.description = changes["description"]
        if "address_text" in changes:
            job.address_text = changes["address_text"]
        if "pincode" in changes:
            job.pincode = changes["pincode"]
        if "funding_plan" in changes:
            job.funding_plan = changes["funding_plan"]

        job.version = int(job.version) + 1
        job.updated_at = now
        if substantive:
            job.last_activity_at = now
        await session.flush()

        await self._record_transition(
            session,
            job=job,
            transition=Transition.EDIT,
            actor_kind=JobActorKind.EMPLOYER,
            actor_id=principal.user_id,
            discriminator=f"v{job.version}",
            reason="job.edited",
            meta={"changed_fields": sorted(changes), "version": int(job.version)},
            now=now,
        )
        idle_days = await self._int_setting(IDLE_DAYS_KEY)
        due = await self._supersede_expiry(session, job=job, idle_days=idle_days, now=now)
        return {
            "job": masking.project(job, audience=masking.Audience.OWNER, now=now),
            "changed_fields": sorted(changes),
            "expires_at": due.isoformat(),
        }

    # -- cancel -----------------------------------------------------------
    async def cancel(
        self,
        session: TransactionSession,
        *,
        principal: Principal,
        job_id: uuid.UUID,
        body: JobCancel,
        actor_is_worker: bool | None = None,
    ) -> dict[str, Any]:
        """Cancel an uncommitted listing or settle an active ESCROW assignment."""
        now = self.clock.now()
        if actor_is_worker is None:
            job = await repo.lock_job(session, job_id)
            if job is None:
                raise NotFound()
            actor_is_worker = (
                job.employer_id != principal.user_id
                and await repo.assigned_worker(session, job_id) == principal.user_id
            )
        if actor_is_worker:
            job = await repo.lock_job(session, job_id)
            if job is None:
                raise NotFound()
            if await repo.assigned_worker(session, job_id) != principal.user_id:
                if (
                    await self._audience(session, job=job, user_id=principal.user_id)
                    is not masking.Audience.WORKER
                ):
                    raise NotFound()
                raise JobConflict(
                    details={"reason": "worker_cancellation_not_supported", "owner_prompt": "12"}
                )
            if job.status in {"ACCEPTED_AWAITING_FUNDING", "BOOKED", "IN_PROGRESS"}:
                result = await cancel_with_settlement(
                    session,
                    job_id=job_id,
                    actor=principal.user_id,
                    worker_cancel=True,
                    reason=body.reason_code.value,
                    now=now,
                    settings=self.settings,
                )
                job = result["job"]
                await self._cancel_scheduled_actions(session, job=job, now=now)
                _enqueue_cancellation(session, job=job, now=now, origin="worker")
                return {
                    "job": masking.project(job, audience=masking.Audience.WORKER, now=now),
                    "assignment_id": result["assignment_id"],
                    "operations": result["operations"],
                }
            raise JobConflict(
                details={"reason": "worker_cancellation_not_supported", "owner_prompt": "12"}
            )
        await self._authorize_employer(session, principal.user_id)
        job = await self._owned_job(session, job_id=job_id, user_id=principal.user_id)
        if job.status in {"ACCEPTED_AWAITING_FUNDING", "BOOKED", "IN_PROGRESS"}:
            result = await cancel_with_settlement(
                session,
                job_id=job_id,
                actor=principal.user_id,
                worker_cancel=False,
                reason=body.reason_code.value,
                now=now,
                settings=self.settings,
            )
            job = result["job"]
            await self._cancel_scheduled_actions(session, job=job, now=now)
            _enqueue_cancellation(session, job=job, now=now, origin="employer")
            return {
                "job": masking.project(job, audience=masking.Audience.OWNER, now=now),
                "assignment_id": result["assignment_id"],
                "operations": result["operations"],
            }
        if job.status not in {OPEN, JobStatus.REQUEST_PENDING.value}:
            raise InvalidStateTransition(
                details={"reason": "job_not_open", "current_status": job.status}
            )
        if job.status == JobStatus.REQUEST_PENDING.value:
            # Prompt 12: a listing with one *unaccepted* offer may still be
            # cancelled by its owner. The withdrawal and the job transition are
            # one transaction, so the worker never sees an offer on a dead
            # listing and no pending request outlives the job it belongs to.
            await self._withdraw_pending_requests(session, job=job, now=now)
        await self._require_no_commitment(session, job_id, for_edit=False)

        previous_status = job.status
        job.status = CANCELLED
        job.cancelled_by = JobActorKind.EMPLOYER.value
        job.cancel_reason = body.reason_code.value
        job.cancelled_at = now
        job.version = int(job.version) + 1
        job.updated_at = now
        await session.flush()
        await self._record_transition(
            session,
            job=job,
            transition=Transition.CANCEL,
            actor_kind=JobActorKind.EMPLOYER,
            actor_id=principal.user_id,
            discriminator=f"v{job.version}",
            reason=f"job.cancelled:{body.reason_code.value}",
            meta={"reason_code": body.reason_code.value, "version": int(job.version)},
            now=now,
            from_status=previous_status,
        )
        await self._cancel_scheduled_actions(session, job=job, now=now)
        _enqueue_cancellation(session, job=job, now=now, origin="employer")
        return {"job": masking.project(job, audience=masking.Audience.OWNER, now=now)}

    async def _withdraw_pending_requests(
        self, session: TransactionSession, *, job: Job, now: dt.datetime
    ) -> None:
        """Withdraw the listing's pending offer(s) as part of its cancellation.

        The lifecycle rule is Prompt 12's: a request is withdrawn, its expiry
        generation is retired and the worker is told. Committing this inside the
        cancellation transaction is the only ordering that cannot leave an
        actionable offer pointing at a cancelled listing.
        """
        from app.modules.requests import repository as request_repository
        from app.modules.requests.service import RequestService

        # The payment mode is irrelevant here: only withdrawal, its timer and its
        # notification are applied, and no offer is created.
        requests_service = RequestService(
            None, self.clock, self.settings, deployment_payment_mode="RECORD_ONLY"
        )
        for request in await request_repository.pending_requests(session, job.id):
            request.status = "WITHDRAWN"
            request.updated_at = now
            await session.flush()
            await requests_service._cancel_expiry(
                session, request_id=request.id, now=now, reason="job_cancelled"
            )
            requests_service._enqueue(
                session,
                event_key=f"request.withdrawn:{request.id}",
                event_type="request.withdrawn",
                aggregate_type="job_request",
                aggregate_id=request.id,
                payload={
                    "user_id": str(request.worker_id),
                    "request_id": str(request.id),
                    "job_id": str(job.id),
                    "role": "worker",
                },
                now=now,
            )

    async def _cancel_scheduled_actions(
        self, session: TransactionSession, *, job: Job, now: dt.datetime
    ) -> None:
        """Retire the job's pending scheduler work on cancellation.

        ``JOB_EXPIRE`` is cancelled exactly as Prompt 10 established; the
        Prompt 11 ``MATCH_BLAST`` trigger is cancelled the same way so a
        cancelled job leaves nothing claimable (the blast handler would only
        complete as an obsolete no-op). A generation already claimed is
        cancelled too: its fence then rejects the stale worker.
        """
        from app.modules.discovery.service import MATCH_BLAST
        from app.modules.scheduler import service as scheduler

        for action_type in (JOB_EXPIRE, MATCH_BLAST):
            # Nothing pending to cancel is not an error: the action either
            # already fired (the state check above would have refused) or was
            # superseded away. Suppression is the documented contract.
            with contextlib.suppress(scheduler.InvalidActionStateError):
                await scheduler.cancel(
                    session,
                    action_type=action_type,
                    entity_id=job.id,
                    reason="job_cancelled",
                    now=now,
                )

    # -- shared helpers ---------------------------------------------------
    async def _owned_job(
        self, session: TransactionSession, *, job_id: uuid.UUID, user_id: uuid.UUID
    ) -> Job:
        """Lock the job and require ownership; non-owners get a plain 404."""
        job = await repo.lock_job(session, job_id)
        if job is None or job.employer_id != user_id:
            raise NotFound()
        return job

    async def _require_no_commitment(
        self, session: TransactionSession, job_id: uuid.UUID, *, for_edit: bool
    ) -> None:
        """Refuse when a commitment makes the requested change unsafe.

        Editing additionally refuses once *any* request row exists: once a worker
        has been asked, the advertised terms are no longer a private draft.
        """
        if await repo.pending_request_exists(session, job_id) or (
            for_edit and await repo.any_request_exists(session, job_id)
        ):
            raise JobConflict(details={"reason": "job_has_requests", "owner_prompt": "11"})
        # Money is checked before the assignment that carries it: escrow exists
        # only while an assignment does, so testing the assignment first would
        # make the Prompt 14 settlement hook unreachable and always report the
        # less specific reason.
        if await repo.tranche_exists(session, job_id):
            raise JobConflict(
                details={
                    "reason": "cancellation_requires_settlement",
                    "owner_prompt": "14",
                },
            )
        if await repo.work_record_exists(session, job_id):
            raise JobConflict(details={"reason": "job_has_work_records", "owner_prompt": "15"})
        if await repo.live_assignment_exists(session, job_id):
            raise JobConflict(details={"reason": "job_has_assignment", "owner_prompt": "12"})
        if await repo.active_reservation_exists(session, job_id):
            raise JobConflict(
                details={"reason": "job_has_active_reservation", "owner_prompt": "12"}
            )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def require_consents(session: TransactionSession, user_id: uuid.UUID) -> None:
    """Require current consent for the notice versions the review gate used.

    Reuses the Prompt 05 rule verbatim (:func:`consent_is_current`, which owns
    the version + content-digest comparison) rather than defining a second
    consent system or a second copy of that policy.
    """
    from app.modules.users.service import consent_is_current

    for notice_type in REQUIRED_NOTICE_TYPES:
        row = await repo.latest_consent(session, user_id=user_id, consent_type=notice_type)
        if not consent_is_current(row, notice_type):
            raise EmployerNotEligible(details={"reason": "consent_required"})


async def authorize_employer(session: TransactionSession, user_id: uuid.UUID) -> Any:
    """Re-read and lock live employer authority inside the transaction.

    The single employer-verification implementation (Prompt 10), reused by the
    Prompt 11 discovery module. Lock order: ``users`` -> ``user_roles`` ->
    ``employer_profiles``, the same order the profile/role mutation paths use,
    so a concurrent suspension or profile review serializes behind (or ahead of)
    this check instead of interleaving with it.
    """
    user = await repo.lock_user(session, user_id)
    if user is None or user.deleted_at is not None:
        raise EmployerNotEligible(details={"reason": "account_unavailable"})
    if user.status in {"suspended", "deleted", "rejected"}:
        raise EmployerNotEligible(details={"reason": "account_unavailable"})
    role = await repo.lock_employer_role(session, user_id)
    if role is None or role.role_status != "active":
        raise EmployerNotEligible(details={"reason": "employer_role_not_active"})
    if user.adult_eligibility_status not in {"self_declared", "independently_verified"}:
        raise EmployerNotEligible(details={"reason": "adult_eligibility_required"})
    profile = await repo.lock_employer_profile(session, user_id)
    if profile is None or not _profile_complete(profile):
        raise EmployerNotEligible(details={"reason": "employer_profile_incomplete"})
    await require_consents(session, user_id)
    return profile


def _profile_complete(profile: Any) -> bool:
    """The Prompt 05 employer review prerequisites, re-checked live."""
    if profile.employer_type not in {"individual", "organisation"}:
        return False
    if not profile.display_name:
        return False
    if not all((profile.state_id, profile.district_id, profile.block_id)):
        return False
    if profile.employer_type == "organisation":
        return bool(profile.contact_person_name and profile.contact_person_role)
    return True


def _shift_seconds(start: dt.time, end: dt.time) -> int:
    return (end.hour * 3600 + end.minute * 60 + end.second) - (
        start.hour * 3600 + start.minute * 60 + start.second
    )


def _create_values(body: JobCreate) -> dict[str, Any]:
    return {
        "trade_id": body.trade_id,
        "job_type": body.job_type,
        "start_date": body.start_date,
        "end_date": body.end_date,
        "start_time": body.start_time,
        "shift_end_time": body.shift_end_time,
        "wage_per_day_paise": body.wage_per_day_paise,
        "rate_per_hour_paise": body.rate_per_hour_paise,
        "max_hours": body.max_hours,
        "state_id": body.state_id,
        "district_id": body.district_id,
        "block_id": body.block_id,
    }


def _patch_values(supplied: dict[str, Any], job: Job) -> dict[str, Any]:
    """Only fields whose supplied value actually differs from the stored one."""
    allowed = {
        "title",
        "description",
        "trade_id",
        "start_date",
        "end_date",
        "start_time",
        "shift_end_time",
        "wage_per_day_paise",
        "rate_per_hour_paise",
        "max_hours",
        "state_id",
        "district_id",
        "block_id",
        "address_text",
        "pincode",
        "funding_plan",
    }
    changes: dict[str, Any] = {}
    for field, value in supplied.items():
        if field == "expected_version" or field not in allowed:
            continue
        if getattr(job, field) != value:
            changes[field] = value
    return changes


def _merge_terms(job: Job, changes: dict[str, Any]) -> dict[str, Any]:
    """Combine the stored row with the requested changes for re-validation.

    A work-type switch is refused earlier by the field allowlist (``job_type``
    is not an editable field in Prompt 10), so the pay-term shape cannot be
    silently converted between daily and hourly after publication.
    """
    return {
        "trade_id": changes.get("trade_id", job.trade_id),
        "job_type": job.job_type,
        "start_date": changes.get("start_date", job.start_date),
        "end_date": changes.get("end_date", job.end_date),
        "start_time": changes.get("start_time", job.start_time),
        "shift_end_time": changes.get("shift_end_time", job.shift_end_time),
        "wage_per_day_paise": changes.get("wage_per_day_paise", job.wage_per_day_paise),
        "rate_per_hour_paise": changes.get("rate_per_hour_paise", job.rate_per_hour_paise),
        "max_hours": changes.get("max_hours", job.max_hours),
        "state_id": changes.get("state_id", job.state_id),
        "district_id": changes.get("district_id", job.district_id),
        "block_id": changes.get("block_id", job.block_id),
    }


#: Terms whose change is a substantive activity for the idle-expiry rule.
SUBSTANTIVE_FIELDS = frozenset(
    {
        "title",
        "trade_id",
        "start_date",
        "end_date",
        "start_time",
        "shift_end_time",
        "wage_per_day_paise",
        "rate_per_hour_paise",
        "max_hours",
        "state_id",
        "district_id",
        "block_id",
    }
)


def _substantive(terms: dict[str, Any], job: Job) -> bool:
    return any(terms.get(field) != getattr(job, field) for field in SUBSTANTIVE_FIELDS)


def _creation_meta(job: Job, *, source: str) -> dict[str, Any]:
    """Bounded, non-sensitive creation provenance (never the address text)."""
    return {
        "source": source,
        "job_type": job.job_type,
        "trade_id": str(job.trade_id),
        "start_date": job.start_date.isoformat(),
        "end_date": job.end_date.isoformat(),
        "days_count": job.days_count,
        "workers_needed": job.workers_needed,
        "funding_plan": job.funding_plan,
    }


def _enqueue_cancellation(
    session: TransactionSession, *, job: Job, now: dt.datetime, origin: str
) -> None:
    """Durable notification intent in the same transaction as the transition."""
    session.raw.add(
        OutboxEvent(
            event_key=f"job.cancelled:{job.id}:v{job.version}",
            event_type="job.cancelled",
            aggregate_type="job",
            aggregate_id=job.id,
            payload={
                "user_id": str(job.employer_id),
                "job_id": str(job.id),
                "origin": origin,
            },
            next_attempt_at=now,
        )
    )


__all__ = [
    "IST",
    "JOB_ENTITY",
    "JOB_EXPIRE",
    "EmployerNotEligible",
    "JobConflict",
    "JobService",
    "Principal",
    "expiry_deadline",
    "idle_deadline",
    "start_date_deadline",
]
