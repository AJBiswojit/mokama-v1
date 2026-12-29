"""Job requests and booking commitments (Prompt 12).

Layering follows the established modules: this service holds the business rules,
:mod:`app.modules.requests.repository` holds the SQL, and
:mod:`app.modules.requests.router` is the HTTP boundary. Transaction ownership is
the caller's: an entry point either accepts the caller-owned
``TransactionSession`` (HTTP idempotency context, scheduler handler) or owns
exactly one :class:`~app.core.uow.UnitOfWork`, and never commits.

Scope: employer request creation, worker acceptance and rejection, employer
withdrawal, reading, expiry, the RECORD_ONLY booking commitment and the answered
-response statistics. Funding, capture, release, refund, work execution and
disputes belong to Prompts 13-17 and are refused by name here.

Authorization reuses the existing mechanisms verbatim — no second verification
system:

* :func:`app.modules.jobs.service.authorize_employer` for the acting employer
  (account, employer role, complete profile, adult eligibility, current consent);
* :func:`app.modules.discovery.repository.lock_worker_chain` plus the Prompt 11
  eligibility assertions for the acting worker;
* the participant relationship on the row itself for every request operation.

Lock order (binding, D-12-03)
----------------------------
::

    users -> user_roles -> worker_profiles        (worker chain: sender and actor)
    users -> user_roles -> employer_profiles      (employer chain)
    jobs -> job_requests -> booking_assignments -> booking_reservations
    -> job_interest (+ append-only history) -> honour rows -> scheduled_actions

Two properties make this invertible-free rather than merely conventional:

* the two authority chains are never held in opposite orders by two
  transactions — when both are needed (acceptance re-authorizes the employer)
  the actor's own chain is taken first and the counterparty's second, and both
  are single-row-per-table locks that only ever conflict in the same direction
  because the actor's own ``users`` row is always the first lock in the
  transaction;
* Prompt 11's job-scoped handlers (``MATCH_BLAST``, ``INTEREST_BATCH_SUMMARY``)
  take ``jobs -> {worker chain in ascending user-id order} -> scheduled_actions``,
  which is a prefix-compatible order: jobs before worker rows, action last. The
  one interaction worth stating is a worker posting interest (worker chain, then
  job) while a request is being sent (job, then that worker's chain). Prompt 11
  necessarily holds the worker row while it locks the job; this module takes the
  job first, so the two can deadlock only if both wait on each other for the same
  pair. PostgreSQL resolves that with a bounded, fully-rolled-back retry:
  :class:`~app.core.errors.TransactionConflict` is raised to the caller rather
  than silently retried inside a transaction that already wrote rows.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any, Final, Protocol

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range

from app.core.clock import Clock
from app.core.errors import (
    AppError,
    Conflict,
    Forbidden,
    NotFound,
    ValidationFailed,
)
from app.core.uow import TransactionSession
from app.db.models.enums import InterestStatus, PaymentMode, RequestSource
from app.db.models.identity import User, WorkerProfile
from app.db.models.jobs import (
    BookingAssignment,
    BookingReservation,
    Job,
    JobRequest,
    JobStatusEvent,
)
from app.db.models.trust_ops import OutboxEvent
from app.modules.discovery import eligibility as discovery_eligibility
from app.modules.discovery import repository as discovery_repository
from app.modules.jobs import repository as job_repository
from app.modules.jobs.service import authorize_employer
from app.modules.jobs.state import (
    OPEN,
    JobActorKind,
    Transition,
    occurrence_key,
)
from app.modules.requests import masking, offers
from app.modules.requests import repository as repo
from app.modules.requests.state import (
    ACCEPTED,
    EXPIRED,
    PENDING,
    REJECTED,
    WITHDRAWN,
    RequestActor,
    RequestTransition,
    edge_for,
    require_actor,
)

#: One scheduler action Prompt 12 owns and activates.
REQUEST_EXPIRE: Final[str] = "REQUEST_EXPIRE"
REQUEST_ENTITY: Final[str] = "job_request"

#: Typed business settings read by this module.
REQUEST_TTL_KEY: Final[str] = "REQUEST_TTL_SECONDS"

#: Job states in which a new request may be created.
REQUESTABLE_JOB_STATES: Final[frozenset[str]] = frozenset({OPEN})

#: Employer job statuses that block an ordinary cancellation now that requests
#: exist. ``OPEN`` with no request is still the Prompt 10 path.
CANCELLABLE_JOB_STATES: Final[frozenset[str]] = frozenset({OPEN, "REQUEST_PENDING"})


class SettingsReader(Protocol):
    """The typed business-settings service (``SettingsService.get``)."""

    async def get(self, key: str) -> Any: ...


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated actor, already established by Prompt 04."""

    user_id: uuid.UUID
    session_id: uuid.UUID


#: --- errors -----------------------------------------------------------------


class RequestConflict(Conflict):
    """A commitment or concurrency fact makes the requested change unsafe."""

    code = "CONFLICT"
    default_message = "The request conflicts with the current state."


class RequestNotAvailableError(AppError):
    """The request cannot be acted on in its current state (non-enumerating)."""

    code = "CONFLICT"
    http_status = 409
    message_code = "error.conflict"
    default_message = "The request is no longer available."


class WorkerBusy(RequestConflict):
    """The worker already holds incompatible work over an offered interval."""

    code = "WORKER_BUSY"
    default_message = "The worker is already booked for overlapping work."


class WorkersNotEligible(Forbidden):
    """The worker is not currently eligible to receive this offer."""

    code = "FORBIDDEN"
    default_message = "You do not have permission to perform this action."


class EscrowUnavailableError(RequestNotAvailableError):
    """ESCROW acceptance is closed until the funding lifecycle exists (D-12-05)."""

    code = "CONFLICT"
    default_message = "Escrow booking is not available yet."


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ist_day_window(now: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    """The half-open IST business-day window containing ``now`` (Prompt 11's)."""
    return discovery_eligibility.ist_day_window(now)


async def preferred_payment_mode(settings_reader: SettingsReader) -> str:
    """The deployment's effective offered payment mode, or fail closed.

    Part M allows ESCROW and RECORD_ONLY; ``MOCK`` is forbidden for real users and
    is never persisted as an offer. An unknown value is an operator error, not a
    silent downgrade, so it raises rather than guessing.
    """
    raw = await settings_reader.get("__payment_mode__")
    mode = str(raw)
    if mode in {PaymentMode.ESCROW.value, PaymentMode.RECORD_ONLY.value}:
        return mode
    raise EscrowUnavailableError(
        details={"reason": "payment_mode_unsupported", "payment_mode": mode}
    )


def offered_payment_mode(deployment_mode: str) -> str:
    """The mode a new offer discloses (Part M1: never decided at acceptance).

    ``ESCROW`` is a valid *offer* even while acceptance of it is closed; the
    worker is told the truth about the arrangement up front and the acceptance
    path refuses with :class:`EscrowUnavailableError` until Prompts 13-14 exist.
    """
    if deployment_mode == PaymentMode.ESCROW.value:
        return PaymentMode.ESCROW.value
    if deployment_mode == PaymentMode.RECORD_ONLY.value:
        return PaymentMode.RECORD_ONLY.value
    raise EscrowUnavailableError(details={"reason": "payment_mode_unsupported"})


def request_deadline(
    *, sent_at: dt.datetime, ttl_seconds: int, first_shift: dt.datetime
) -> dt.datetime:
    """``min(sent_at + REQUEST_TTL_SECONDS, first_shift_start)`` (Part M1).

    Both inputs are timezone-aware instants and the result is the authoritative
    business deadline. It is captured once at creation and never recomputed, so a
    later settings change cannot silently rewrite an outstanding offer.
    """
    return min(sent_at + dt.timedelta(seconds=ttl_seconds), first_shift)


def first_shift_not_started(job: Job, *, now: dt.datetime) -> bool:
    """Part M1's "not started" boundary: the first shift instant, not a date."""
    return now < offers.first_shift_start(job)


def reopenable(job: Job, *, now: dt.datetime) -> bool:
    """Whether a terminated request may reopen the job (D-12-08).

    Reopening is refused once the first shift has begun (Part M1: past shifts are
    never reopened) and for any job that is no longer the ``REQUEST_PENDING``
    listing in good standing.
    """
    return first_shift_not_started(job, now=now) and job.status == "REQUEST_PENDING"


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class RequestService:
    def __init__(
        self,
        sessions: Any,
        clock: Clock,
        settings_reader: SettingsReader,
        *,
        deployment_payment_mode: str,
        mock_allowed: bool = False,
    ) -> None:
        self.sessions = sessions
        self.clock = clock
        self.settings = settings_reader
        self.deployment_payment_mode = deployment_payment_mode
        self.mock_allowed = mock_allowed

    # -- settings ---------------------------------------------------------
    async def _request_ttl(self) -> int:
        value = await self.settings.get(REQUEST_TTL_KEY)
        ttl = int(value)
        if ttl <= 0:
            raise ValidationFailed(details={"reason": "invalid_request_ttl"})
        return ttl

    # -- authority --------------------------------------------------------
    async def _assert_worker_can_be_offered(
        self, session: TransactionSession, *, worker_user_id: uuid.UUID
    ) -> WorkerProfile:
        """Worker eligibility for *receiving* a new offer.

        Mirrors the Prompt 11 candidate gates so a solicitation can never reach a
        worker discovery itself would exclude: active account, active worker
        role, adult eligibility, complete profile, current role-scoped consent and
        the fixed 24-hour effective availability.
        """
        user, role, profile = await discovery_repository.lock_worker_chain(session, worker_user_id)
        if (
            user is None
            or user.deleted_at is not None
            or user.status != discovery_eligibility.ACTIVE_ACCOUNT_STATUS
        ):
            raise WorkersNotEligible(details={"reason": "worker_account_unavailable"})
        if user.adult_eligibility_status not in discovery_eligibility.ADULT_ELIGIBLE_STATES:
            raise WorkersNotEligible(details={"reason": "worker_adult_eligibility_required"})
        if role is None or role.role_status != discovery_eligibility.ACTIVE_ROLE_STATUS:
            raise WorkersNotEligible(details={"reason": "worker_role_not_active"})
        if (
            profile is None
            or profile.deleted_at is not None
            or int(profile.profile_completeness) < discovery_eligibility.WORKER_PROFILE_COMPLETE
        ):
            raise WorkersNotEligible(details={"reason": "worker_profile_incomplete"})
        for notice_type in discovery_eligibility.REQUIRED_NOTICE_TYPES:
            row = await job_repository.latest_consent(
                session,
                user_id=worker_user_id,
                consent_type=notice_type,
                role=discovery_eligibility.WORKER_ROLE,
            )
            from app.modules.users.service import consent_is_current

            if not consent_is_current(row, notice_type):
                raise WorkersNotEligible(details={"reason": "worker_consent_required"})
        if not discovery_eligibility.effective_available(
            is_available=bool(profile.is_available),
            available_updated_at=profile.available_updated_at,
            now=self.clock.now(),
        ):
            raise WorkersNotEligible(details={"reason": "worker_not_available"})
        return profile

    async def _lock_worker_actor(
        self, session: TransactionSession, user_id: uuid.UUID
    ) -> tuple[Any, Any, WorkerProfile]:
        """Lock the acting worker's chain and assert *session-holding* eligibility.

        Deliberately weaker than the offer gate: a worker may reject an outstanding
        offer, or accept one within the five-minute response window, even if their
        availability window has since lapsed or browsing is disabled. Part M6
        forbids trapping a worker in unwanted pending commitments, and an explicit
        response is not passive discoverability (D-12-06).
        """
        user, role, profile = await discovery_repository.lock_worker_chain(session, user_id)
        if user is None or user.deleted_at is not None or user.status != "active":
            raise WorkersNotEligible(details={"reason": "worker_account_unavailable"})
        if user.adult_eligibility_status not in discovery_eligibility.ADULT_ELIGIBLE_STATES:
            raise WorkersNotEligible(details={"reason": "worker_adult_eligibility_required"})
        if role is None or role.role_status != discovery_eligibility.ACTIVE_ROLE_STATUS:
            raise WorkersNotEligible(details={"reason": "worker_role_not_active"})
        if profile is None or profile.deleted_at is not None:
            raise WorkersNotEligible(details={"reason": "worker_profile_incomplete"})
        return user, role, profile

    # ------------------------------------------------------------------
    # Request creation (employer)
    # ------------------------------------------------------------------
    async def create_request(
        self,
        session: TransactionSession,
        *,
        principal: Principal,
        job_id: uuid.UUID,
        worker_user_id: uuid.UUID,
        source: str = RequestSource.EMPLOYER_SEARCH.value,
    ) -> dict[str, Any]:
        """Send one offer: lock job, validate, persist offered terms, schedule expiry."""
        now = self.clock.now()
        # 1. Acting employer authority (users -> user_roles -> employer_profiles).
        await authorize_employer(session, principal.user_id)
        # 2. The listing row, locked before every dependent row (D-12-03).
        job = await job_repository.lock_job(session, job_id)
        if job is None or job.employer_id != principal.user_id:
            # Non-owners get the same answer as a missing job: no enumeration.
            raise NotFound()
        if job.status not in REQUESTABLE_JOB_STATES:
            raise RequestConflict(details={"reason": "job_not_open", "current_status": job.status})
        if job.is_hidden:
            raise RequestConflict(details={"reason": "job_hidden"})
        if job.visibility_expires_at is not None and now >= job.visibility_expires_at:
            raise RequestConflict(details={"reason": "job_visibility_expired"})
        if not first_shift_not_started(job, now=now):
            raise RequestConflict(details={"reason": "job_already_started"})
        # The authoritative Prompt 10 expiry deadline must still be in the future.
        idle_days = int(await self.settings.get("JOB_IDLE_EXPIRY_DAYS"))
        from app.modules.jobs.service import expiry_deadline

        if now >= expiry_deadline(
            start_date=job.start_date,
            created_at=job.created_at,
            last_activity_at=job.last_activity_at,
            idle_days=idle_days,
        ):
            raise RequestConflict(details={"reason": "job_expired"})

        # 3. The offered deadline must be feasible: a request that could only
        #    expire instantly is never sent (Part M1).
        ttl = await self._request_ttl()
        sent_at = now
        deadline = request_deadline(
            sent_at=sent_at, ttl_seconds=ttl, first_shift=offers.first_shift_start(job)
        )
        if deadline <= sent_at:
            raise RequestConflict(details={"reason": "no_feasible_response_window"})

        # 4. Durable pair identity: one solicitation per listing per worker, ever.
        existing = await repo.request_pair(session, job_id=job.id, worker_id=worker_user_id)
        if existing is not None:
            raise RequestConflict(
                details={
                    "reason": "worker_already_requested",
                    "existing_status": existing.status,
                }
            )
        outstanding = await repo.pending_request_for_job(session, job.id)
        if outstanding is not None:
            raise RequestConflict(
                details={
                    "reason": "job_has_outstanding_request",
                    "worker_id": str(outstanding.worker_id),
                }
            )
        # A live assignment blocks a second solicitation; a terminal one does
        # not. Prompt 15 reopens a no-showed listing for its remaining dates
        # with the original assignment cancelled, and that relisted job must
        # be able to solicit a replacement worker.
        if await repo.live_assignment_exists(session, job.id):
            raise RequestConflict(details={"reason": "job_has_assignment"})

        # 5. Worker eligibility for receiving an offer, then the remaining gates.
        profile = await self._assert_worker_can_be_offered(session, worker_user_id=worker_user_id)
        if not await repo.worker_has_trade(
            session, worker_profile_id=profile.id, trade_id=job.trade_id
        ):
            raise WorkersNotEligible(details={"reason": "worker_trade_mismatch"})
        if await repo.blocked_between(
            session, first_user_id=job.employer_id, second_user_id=worker_user_id
        ):
            raise WorkersNotEligible(details={"reason": "blocked_relationship"})
        slots = offers.shift_slots(job)
        if await repo.worker_overlap_exists(
            session, worker_id=worker_user_id, slots=slots, exclude_job_id=job.id
        ):
            raise WorkerBusy(details={"reason": "worker_busy"})

        # 6. Persist the offer with its immutable terms; the job moves to
        #    REQUEST_PENDING in the same transaction.
        payment_mode = offered_payment_mode(self.deployment_payment_mode)
        financial = None
        if payment_mode == PaymentMode.ESCROW.value:
            from app.modules.payments.policy import financial_terms

            if not self.mock_allowed:
                raise self._escrow_unavailable()
            financial = await financial_terms(
                self.settings,
                requested_plan=job.funding_plan,
                job_type=job.job_type,
                days=int(job.days_count or 1),
                mock=True,
            )
        snapshot = offers.offer_snapshot(
            job=job,
            worker_id=worker_user_id,
            payment_mode=payment_mode,
            now=now,
            financial=financial,
        )
        request = JobRequest(
            id=uuid.uuid4(),
            job_id=job.id,
            worker_id=worker_user_id,
            employer_id=job.employer_id,
            status=PENDING,
            sent_at=sent_at,
            expires_at=deadline,
            source=source,
            offer_snapshot=snapshot,
            payment_mode=payment_mode,
            offer_version=int(job.version),
            created_at=now,
            updated_at=now,
        )
        await session.flush()
        await repo.add_request(session, request)

        previous_status = job.status
        job.status = "REQUEST_PENDING"
        job.version = int(job.version) + 1
        job.updated_at = now
        await session.flush()
        await self._record_job_transition(
            session,
            job=job,
            transition=Transition.REQUEST_SEND,
            actor_kind=JobActorKind.EMPLOYER,
            actor_id=principal.user_id,
            discriminator=f"request:{request.id}",
            reason="job.request_pending",
            meta={"request_id": str(request.id), "worker_id": str(worker_user_id)},
            now=now,
            from_status=previous_status,
        )

        # 7. Interest integration: never fabricate a worker activation (D-12-07).
        await self._mark_interest_requested(
            session, job_id=job.id, worker_user_id=worker_user_id, now=now
        )

        # 8. Mandatory durable expiry action, committed with the request.
        await self._schedule_expiry(session, request=request, now=now)

        # 9. Durable notification intent for the worker.
        self._enqueue(
            session,
            event_key=f"request.received:{request.id}",
            event_type="request.received",
            aggregate_type="job_request",
            aggregate_id=request.id,
            payload={
                "user_id": str(worker_user_id),
                "request_id": str(request.id),
                "job_id": str(job.id),
                "payment_mode": payment_mode,
                "role": discovery_eligibility.WORKER_ROLE,
            },
            now=now,
        )
        return {
            "request": masking.request_projection(request, job=job, direction="outgoing", now=now)
        }

    async def _mark_interest_requested(
        self,
        session: TransactionSession,
        *,
        job_id: uuid.UUID,
        worker_user_id: uuid.UUID,
        now: dt.datetime,
    ) -> None:
        """Transition an existing voluntary interest to ``REQUESTED``, nothing more.

        A direct employer solicitation does **not** create an interest row and does
        **not** write an activation event: the worker never expressed interest, so
        inventing an ``ACTIVE`` occurrence would fabricate consent and consume
        quota. Only a real ``ACTIVE`` interest moves to ``REQUESTED``, and that
        transition is recorded without an activation occurrence.
        """
        interest = await repo.lock_interest(session, job_id=job_id, worker_id=worker_user_id)
        if interest is None or interest.status != InterestStatus.ACTIVE.value:
            return
        interest.status = InterestStatus.REQUESTED.value
        interest.updated_at = now
        await session.flush()

    async def _schedule_expiry(
        self, session: TransactionSession, *, request: JobRequest, now: dt.datetime
    ) -> None:
        """Create the mandatory ``REQUEST_EXPIRE`` action (idempotent identity)."""
        from app.modules.scheduler import service as scheduler

        await scheduler.schedule(
            session,
            action_type=REQUEST_EXPIRE,
            entity_type=REQUEST_ENTITY,
            entity_id=request.id,
            run_at=request.expires_at,
            payload={
                "request_id": str(request.id),
                "job_id": str(request.job_id),
                "sent_at": request.sent_at.isoformat(),
                "deadline": request.expires_at.isoformat(),
            },
            generation=1,
        )

    # ------------------------------------------------------------------
    # Acceptance (worker)
    # ------------------------------------------------------------------
    async def accept(
        self, session: TransactionSession, *, principal: Principal, request_id: uuid.UUID
    ) -> dict[str, Any]:
        """Accept one live offer, creating the commitment atomically.

        RECORD_ONLY establishes a confirmed booking. ESCROW fails closed until its
        funding, release and lifecycle handlers exist (D-12-05): no reservation is
        left active and no unfunded booking is created.
        """
        now = self.clock.now()
        # 1. The acting worker's own authority chain first.
        _, _, profile = await self._lock_worker_actor(session, principal.user_id)
        # 2. Locate the request without locking, derive the job, then lock in the
        #    binding order: job -> request -> assignment -> reservations.
        peek = await repo.request(session, request_id)
        if peek is None or peek.worker_id != principal.user_id:
            raise NotFound()
        job = await job_repository.lock_job(session, peek.job_id)
        request = await repo.lock_request(session, request_id)
        if job is None or request is None:
            raise NotFound()
        if request.worker_id != principal.user_id:
            raise NotFound()
        # 3. State and deadline. ``now == expires_at`` is expired (Part M1).
        edge = edge_for(RequestTransition.ACCEPT, request.status)
        require_actor(edge, RequestActor.WORKER)
        if now >= request.expires_at:
            raise RequestNotAvailableError(
                details={
                    "reason": "request_expired",
                    "expires_at": request.expires_at.isoformat(),
                }
            )
        if job.status != "REQUEST_PENDING":
            raise RequestNotAvailableError(
                details={"reason": "job_state_moved_on", "current_status": job.status}
            )
        if not first_shift_not_started(job, now=now):
            raise RequestNotAvailableError(details={"reason": "job_already_started"})
        # 4. A legacy or hand-restored row without authoritative offered terms can
        #    never be accepted against invented terms (D-12-01).
        if request.offer_snapshot is None or request.payment_mode is None:
            raise RequestConflict(details={"reason": "offer_provenance_missing"})
        mismatch = offers.verify_offer_matches_job(request.offer_snapshot, job)
        if mismatch is not None:
            raise RequestConflict(details={"reason": mismatch})
        # 5. Counterparty authority is revalidated inside this transaction so a
        #    concurrent suspension cannot be raced by an authorized-looking accept.
        await authorize_employer(session, job.employer_id)
        # 6. Payment-mode contract. The offered mode is authoritative and immutable.
        mode = request.payment_mode
        if mode == PaymentMode.ESCROW.value:
            from app.modules.payments.policy import funding_deadline, validate_terms

            if not self.mock_allowed or self.deployment_payment_mode != PaymentMode.ESCROW.value:
                raise self._escrow_unavailable()
            validate_terms(request.offer_snapshot)
            if funding_deadline(now, offers.first_shift_start(job), request.offer_snapshot) <= now:
                raise RequestConflict(details={"reason": "no_feasible_funding_window"})
        # 7. Overlap advisory; the exclusion constraint remains authoritative.
        slots = offers.shift_slots(job)
        if await repo.worker_overlap_exists(session, worker_id=principal.user_id, slots=slots):
            raise WorkerBusy(details={"reason": "worker_busy"})
        if await repo.blocked_between(
            session, first_user_id=job.employer_id, second_user_id=principal.user_id
        ):
            raise RequestConflict(details={"reason": "blocked_relationship"})

        # 8. The commitment: immutable snapshot, assignment, reservations, history.
        accepted_at = now
        snapshot = offers.acceptance_snapshot(
            request.offer_snapshot,
            accepted_at=accepted_at,
            request_id=request.id,
            payment_mode=mode,
        )
        assignment = BookingAssignment(
            id=uuid.uuid4(),
            job_id=job.id,
            employer_id=job.employer_id,
            worker_id=principal.user_id,
            status="accepted_awaiting_funding" if mode == PaymentMode.ESCROW.value else "booked",
            payment_mode=mode,
            provider="mock" if mode == PaymentMode.ESCROW.value else None,
            terms_snapshot=snapshot,
            snapshot_version=offers.SNAPSHOT_VERSION,
            accepted_at=accepted_at,
            # RECORD_ONLY has no funding window; the deadline is the work start it
            # commits to, expressed as an exact instant (never a fake timer).
            booking_deadline=funding_deadline(now, slots[0][0], snapshot)
            if mode == PaymentMode.ESCROW.value
            else slots[-1][1],
            created_at=now,
            updated_at=now,
        )
        await session.flush()
        await repo.add_assignment(session, assignment)
        await session.flush()
        from app.modules.work.bootstrap import bootstrap

        await bootstrap(session, job=job, assignment=assignment, now=now)

        for index, (start, end) in enumerate(slots):
            reservation = BookingReservation(
                id=uuid.uuid4(),
                assignment_id=assignment.id,
                worker_id=principal.user_id,
                slot_no=index,
                slot=Range(start, end, bounds="[)"),
                active=True,
                created_at=now,
            )
            await repo.add_reservation(session, reservation)
        await session.flush()
        if mode == PaymentMode.RECORD_ONLY.value:
            # Prompt 15: RECORD_ONLY bookings activate attendance timers at
            # acceptance (ESCROW activates when funding completes the booking).
            from app.modules.work.lifecycle import schedule_activation

            await schedule_activation(session, assignment, now, settings=self.settings)

        # The request records the answered observation; the transition is the
        # single source of truth for both the status and the measurement.
        request.status = ACCEPTED
        request.responded_at = accepted_at
        request.response_seconds = max(0, int((accepted_at - request.sent_at).total_seconds()))
        request.updated_at = now

        previous_job_status = job.status
        job.status = "ACCEPTED_AWAITING_FUNDING" if mode == PaymentMode.ESCROW.value else "BOOKED"
        job.version = int(job.version) + 1
        job.updated_at = now
        await session.flush()
        await self._record_job_transition(
            session,
            job=job,
            transition=Transition.ESCROW_ACCEPT
            if mode == PaymentMode.ESCROW.value
            else Transition.RECORD_ONLY_BOOK,
            actor_kind=JobActorKind.WORKER
            if mode == PaymentMode.ESCROW.value
            else JobActorKind.EMPLOYER,
            actor_id=principal.user_id if mode == PaymentMode.ESCROW.value else job.employer_id,
            discriminator=f"request:{request.id}",
            reason="job.awaiting_funding" if mode == PaymentMode.ESCROW.value else "job.booked",
            meta={
                "request_id": str(request.id),
                "assignment_id": str(assignment.id),
                "payment_mode": mode,
            },
            now=now,
            from_status=previous_job_status,
        )

        # 9. Cancel the now-obsolete expiry generation, then update statistics.
        await self._cancel_expiry(
            session, request_id=request.id, now=now, reason="request_accepted"
        )
        if mode == PaymentMode.ESCROW.value:
            from app.modules.payments.funding import schedule_window

            await schedule_window(session, assignment=assignment, now=now)
        await self._refresh_response_stats(session, profile=profile, worker_id=principal.user_id)

        # 10. Honour: RECORD_ONLY fast-accept is producible now (D-12-11); ESCROW
        #     is deferred to the confirmed-funding workflow and never runs here.
        honour = await self._maybe_fast_accept(
            session,
            job=job,
            request=request,
            assignment=assignment,
            now=now,
        )

        # 11. Durable notification intent, committed with the booking.
        self._enqueue(
            session,
            event_key=f"request.accepted:{request.id}",
            event_type="request.accepted",
            aggregate_type="job_request",
            aggregate_id=request.id,
            payload={
                "user_id": str(job.employer_id),
                "request_id": str(request.id),
                "job_id": str(job.id),
                "payment_mode": mode,
                "role": discovery_eligibility.EMPLOYER_ROLE,
            },
            now=now,
        )
        return {
            "request": masking.request_projection(request, job=job, direction="incoming", now=now),
            "assignment": masking.assignment_view(
                assignment_status=assignment.status,
                payment_mode=assignment.payment_mode,
                terms=assignment.terms_snapshot,
                accepted_at=assignment.accepted_at,
            ),
            "honour": honour,
        }

    def _escrow_unavailable(self) -> EscrowUnavailableError:
        """The fail-closed ESCROW refusal, with its owning prompts stated."""
        return EscrowUnavailableError(
            details={
                "reason": "escrow_booking_unavailable",
                "owner_prompt": "14",
                "offered_payment_mode": PaymentMode.ESCROW.value,
                "boundary": "future_prompt_owned",
            }
        )

    # ------------------------------------------------------------------
    # Rejection (worker)
    # ------------------------------------------------------------------
    async def reject(
        self, session: TransactionSession, *, principal: Principal, request_id: uuid.UUID
    ) -> dict[str, Any]:
        """Decline one live offer. No Honour event, no adverse statistic."""
        now = self.clock.now()
        _, _, profile = await self._lock_worker_actor(session, principal.user_id)
        peek = await repo.request(session, request_id)
        if peek is None or peek.worker_id != principal.user_id:
            raise NotFound()
        job = await job_repository.lock_job(session, peek.job_id)
        request = await repo.lock_request(session, request_id)
        if job is None or request is None or request.worker_id != principal.user_id:
            raise NotFound()
        edge = edge_for(RequestTransition.REJECT, request.status)
        require_actor(edge, RequestActor.WORKER)
        if now >= request.expires_at:
            raise RequestNotAvailableError(details={"reason": "request_expired"})

        answered_at = now
        request.status = REJECTED
        request.responded_at = answered_at
        request.response_seconds = max(0, int((answered_at - request.sent_at).total_seconds()))
        request.updated_at = now
        await session.flush()
        await self._close_job_after_request(
            session,
            job=job,
            request=request,
            actor_kind=JobActorKind.EMPLOYER,
            actor_id=principal.user_id,
            reason="request.rejected",
            now=now,
        )
        await self._cancel_expiry(
            session, request_id=request.id, now=now, reason="request_rejected"
        )
        await self._refresh_response_stats(session, profile=profile, worker_id=principal.user_id)
        self._enqueue(
            session,
            event_key=f"request.rejected:{request.id}",
            event_type="request.rejected",
            aggregate_type="job_request",
            aggregate_id=request.id,
            payload={
                "user_id": str(job.employer_id),
                "request_id": str(request.id),
                "job_id": str(job.id),
                "role": discovery_eligibility.EMPLOYER_ROLE,
            },
            now=now,
        )
        return {
            "request": masking.request_projection(request, job=job, direction="incoming", now=now)
        }

    # ------------------------------------------------------------------
    # Withdrawal (employer)
    # ------------------------------------------------------------------
    async def withdraw(
        self,
        session: TransactionSession,
        *,
        principal: Principal,
        job_id: uuid.UUID,
        request_id: uuid.UUID,
    ) -> dict[str, Any]:
        """Withdraw a pending offer. No worker response observation, no penalty."""
        now = self.clock.now()
        await authorize_employer(session, principal.user_id)
        job = await job_repository.lock_job(session, job_id)
        if job is None or job.employer_id != principal.user_id:
            raise NotFound()
        request = await repo.lock_request(session, request_id)
        if request is None or request.job_id != job.id:
            raise NotFound()
        edge = edge_for(RequestTransition.WITHDRAW, request.status)
        require_actor(edge, RequestActor.EMPLOYER)

        request.status = WITHDRAWN
        # Withdrawal is not a worker response: no responded_at, no measurement.
        request.updated_at = now
        await session.flush()
        await self._close_job_after_request(
            session,
            job=job,
            request=request,
            actor_kind=JobActorKind.EMPLOYER,
            actor_id=principal.user_id,
            reason="request.withdrawn",
            now=now,
        )
        await self._cancel_expiry(
            session, request_id=request.id, now=now, reason="request_withdrawn"
        )
        self._enqueue(
            session,
            event_key=f"request.withdrawn:{request.id}",
            event_type="request.withdrawn",
            aggregate_type="job_request",
            aggregate_id=request.id,
            payload={
                "user_id": str(request.worker_id),
                "request_id": str(request.id),
                "job_id": str(job.id),
                "role": discovery_eligibility.WORKER_ROLE,
            },
            now=now,
        )
        return {
            "request": masking.request_projection(request, job=job, direction="outgoing", now=now)
        }

    # ------------------------------------------------------------------
    # Block-driven termination (Prompt 18)
    # ------------------------------------------------------------------
    async def terminate_pending_between(
        self,
        session: TransactionSession,
        *,
        blocker_id: uuid.UUID,
        subject_id: uuid.UUID,
        now: dt.datetime,
    ) -> int:
        """Terminate every PENDING request between blocker and subject.

        Runs inside the block-creation transaction, so the block and the
        terminations commit or roll back together. Only the existing
        Prompt 12 edges are used, direction-aware: an employer-blocker
        withdraws their own offer; a worker-blocker rejects a live offer
        (measured exactly like ``reject``) or expires an already-due one.
        Confirmed bookings and everything downstream (assignments,
        reservations, wages, disputes, evidence) are never touched:
        candidates are re-locked and revalidated as PENDING, so a
        concurrently accepted request keeps its booking.

        Lock order mirrors accept/reject/expire (worker profile -> jobs ->
        requests, each in id order), so block creation cannot deadlock
        against a simultaneous acceptance — PostgreSQL serializes the
        race on the row locks and exactly one side's outcome stands.
        """
        candidates = await repo.pending_requests_between(
            session, first_user_id=blocker_id, second_user_id=subject_id
        )
        if not candidates:
            return 0
        profile: WorkerProfile | None = None
        if any(worker_id == blocker_id for _, _, _, worker_id in candidates):
            profile = await repo.lock_worker_profile(session, blocker_id)
        jobs: dict[uuid.UUID, Job] = {}
        for job_id in sorted({job_id for job_id, _, _, _ in candidates}):
            job = await job_repository.lock_job(session, job_id)
            if job is not None:
                jobs[job_id] = job
        requests: dict[uuid.UUID, JobRequest] = {}
        for request_id in sorted({request_id for _, request_id, _, _ in candidates}):
            found = await repo.lock_request(session, request_id)
            if found is not None:
                requests[request_id] = found
        terminated = 0
        for job_id, request_id, employer_id, worker_id in candidates:
            job = jobs.get(job_id)
            request = requests.get(request_id)
            if job is None or request is None or request.status != PENDING:
                continue
            if employer_id == blocker_id and worker_id == subject_id:
                await self._terminate_blocked_withdrawal(
                    session, job=job, request=request, blocker_id=blocker_id, now=now
                )
                terminated += 1
            elif employer_id == subject_id and worker_id == blocker_id:
                await self._terminate_blocked_worker_outcome(
                    session,
                    job=job,
                    request=request,
                    blocker_id=blocker_id,
                    profile=profile,
                    now=now,
                )
                terminated += 1
        return terminated

    async def _terminate_blocked_withdrawal(
        self,
        session: TransactionSession,
        *,
        job: Job,
        request: JobRequest,
        blocker_id: uuid.UUID,
        now: dt.datetime,
    ) -> None:
        """Employer blocked the worker: the withdraw edge, block-reasoned."""
        edge = edge_for(RequestTransition.WITHDRAW, request.status)
        require_actor(edge, RequestActor.EMPLOYER)
        request.status = WITHDRAWN
        request.updated_at = now
        await session.flush()
        await self._close_job_after_request(
            session,
            job=job,
            request=request,
            actor_kind=JobActorKind.EMPLOYER,
            actor_id=blocker_id,
            reason="request.withdrawn:blocked",
            now=now,
        )
        await self._cancel_expiry(
            session, request_id=request.id, now=now, reason="request_withdrawn_blocked"
        )
        self._enqueue(
            session,
            event_key=f"request.withdrawn:{request.id}",
            event_type="request.withdrawn",
            aggregate_type="job_request",
            aggregate_id=request.id,
            payload={
                "user_id": str(request.worker_id),
                "request_id": str(request.id),
                "job_id": str(job.id),
                "role": discovery_eligibility.WORKER_ROLE,
            },
            now=now,
        )

    async def _terminate_blocked_worker_outcome(
        self,
        session: TransactionSession,
        *,
        job: Job,
        request: JobRequest,
        blocker_id: uuid.UUID,
        profile: WorkerProfile | None,
        now: dt.datetime,
    ) -> None:
        """Worker blocked the employer: reject a live offer, expire a due one."""
        if now < request.expires_at:
            edge = edge_for(RequestTransition.REJECT, request.status)
            require_actor(edge, RequestActor.WORKER)
            request.status = REJECTED
            request.responded_at = now
            request.response_seconds = max(0, int((now - request.sent_at).total_seconds()))
            request.updated_at = now
            await session.flush()
            await self._close_job_after_request(
                session,
                job=job,
                request=request,
                actor_kind=JobActorKind.EMPLOYER,
                actor_id=blocker_id,
                reason="request.rejected:blocked",
                now=now,
            )
            await self._cancel_expiry(
                session, request_id=request.id, now=now, reason="request_rejected_blocked"
            )
            if profile is not None:
                await self._refresh_response_stats(session, profile=profile, worker_id=blocker_id)
            self._enqueue(
                session,
                event_key=f"request.rejected:{request.id}",
                event_type="request.rejected",
                aggregate_type="job_request",
                aggregate_id=request.id,
                payload={
                    "user_id": str(job.employer_id),
                    "request_id": str(request.id),
                    "job_id": str(job.id),
                    "role": discovery_eligibility.EMPLOYER_ROLE,
                },
                now=now,
            )
            return
        edge = edge_for(RequestTransition.EXPIRE, request.status)
        require_actor(edge, RequestActor.SYSTEM)
        request.status = EXPIRED
        request.updated_at = now
        await session.flush()
        await self._close_job_after_request(
            session,
            job=job,
            request=request,
            actor_kind=JobActorKind.SYSTEM,
            actor_id=None,
            reason="request.expired:blocked",
            now=now,
        )
        await self._cancel_expiry(
            session, request_id=request.id, now=now, reason="request_expired_blocked"
        )
        self._enqueue(
            session,
            event_key=f"request.expired:{request.id}",
            event_type="request.expired",
            aggregate_type="job_request",
            aggregate_id=request.id,
            payload={
                "user_id": str(job.employer_id),
                "request_id": str(request.id),
                "job_id": str(job.id),
                "role": discovery_eligibility.EMPLOYER_ROLE,
            },
            now=now,
        )
        if job.status == OPEN:
            self._enqueue(
                session,
                event_key=f"job.reopened:{job.id}:v{job.version}",
                event_type="job.reopened",
                aggregate_type="job",
                aggregate_id=job.id,
                payload={
                    "user_id": str(job.employer_id),
                    "job_id": str(job.id),
                    "role": discovery_eligibility.EMPLOYER_ROLE,
                },
                now=now,
            )

    # ------------------------------------------------------------------
    # Shared transitions
    # ------------------------------------------------------------------
    async def _close_job_after_request(
        self,
        session: TransactionSession,
        *,
        job: Job,
        request: JobRequest,
        actor_kind: JobActorKind,
        actor_id: uuid.UUID | None,
        reason: str,
        now: dt.datetime,
    ) -> None:
        """Return the listing to ``OPEN`` only when reopening remains valid.

        Reopening is not automatic (D-12-08): once the first shift has begun the
        listing becomes ``EXPIRED`` instead, because a past shift is never
        reopened (Part M1). The job-expiry timer is re-armed when the job reopens
        so an idle listing cannot outlive its deadline, and no matching generation
        is ever restarted (Prompt 11's blast is a one-generation action).
        """
        if not first_shift_not_started(job, now=now):
            await self._expire_overdue_listing(
                session, job=job, request=request, reason=f"{reason}:started", now=now
            )
            return

        previous = job.status
        job.status = OPEN
        job.version = int(job.version) + 1
        job.updated_at = now
        await session.flush()
        await self._record_job_transition(
            session,
            job=job,
            transition=Transition.REQUEST_CLOSE,
            actor_kind=actor_kind,
            actor_id=actor_id,
            discriminator=f"request:{request.id}",
            reason=reason,
            meta={"request_id": str(request.id)},
            now=now,
            from_status=previous,
        )
        if await self._rearm_job_expiry(session, job=job, now=now):
            # The listing's own deadline had already passed; a reopen would hand
            # out a listing that is dead on arrival. Close it in this transaction.
            await self._expire_overdue_listing(
                session, job=job, request=request, reason=reason, now=now
            )

    async def _expire_overdue_listing(
        self,
        session: TransactionSession,
        *,
        job: Job,
        request: JobRequest,
        reason: str,
        now: dt.datetime,
    ) -> None:
        """Close a listing whose own validity has run out (never a reopen)."""
        previous = job.status
        job.status = "EXPIRED"
        job.cancelled_by = None
        job.version = int(job.version) + 1
        job.updated_at = now
        await session.flush()
        await self._record_job_transition(
            session,
            job=job,
            transition=Transition.REQUEST_EXPIRE,
            actor_kind=JobActorKind.SYSTEM,
            actor_id=None,
            discriminator=f"request:{request.id}",
            reason=reason,
            meta={"request_id": str(request.id)},
            now=now,
            from_status=previous,
        )
        await self._cancel_expiry_action(session, job=job, now=now)
        self._enqueue(
            session,
            event_key=f"job.expired:{job.id}:v{job.version}",
            event_type="job.expired",
            aggregate_type="job",
            aggregate_id=job.id,
            payload={
                "user_id": str(job.employer_id),
                "job_id": str(job.id),
                "origin": "expiry",
                "role": discovery_eligibility.EMPLOYER_ROLE,
            },
            now=now,
        )

    async def _rearm_job_expiry(
        self, session: TransactionSession, *, job: Job, now: dt.datetime
    ) -> bool:
        """Keep the Prompt 10 expiry obligation alive across a reopen.

        Returns ``True`` when the listing should already be expired: its
        authoritative deadline is at or before ``now``. The caller refuses to
        reopen in that case and closes the listing instead (D-12-08), because
        scheduling a timer in the past would only mean the engine fires it later
        and rewrites a listing a worker may already have been offered.

        Three properties matter and each had a reachable failure mode:

        * **Cancel is not supersession.** A cancel sets ``cancelled``, so a later
          handler for that generation is refused by the fence instead of being
          re-authorised -- and the scheduler's documented semantics are
          supersession. A *pending* generation is therefore superseded
          (cancelled + ``superseded_by``), which also bounds history to one live
          row because it happens under the same ``active_by_entity`` row lock.
        * **Generations must be monotonic.** ``2`` was hard-coded, so the second
          reopen in a listing's life cancelled the live generation and could not
          recreate it: the listing ended up permanently ``OPEN`` with no expiry
          obligation and could solicit workers indefinitely. The next generation
          is ``max(existing) + 1``, the rule ``JobService`` and
          ``users/service.py`` already use.
        * **A completed generation is never rewritten.** A ``done`` row keeps its
          number and result; the reopen schedules a fresh generation instead.
        """
        from app.modules.jobs.service import JOB_ENTITY, JOB_EXPIRE, expiry_deadline
        from app.modules.scheduler import repository as scheduler_repository
        from app.modules.scheduler import service as scheduler

        idle_days = int(await self.settings.get("JOB_IDLE_EXPIRY_DAYS"))
        due = expiry_deadline(
            start_date=job.start_date,
            created_at=job.created_at,
            last_activity_at=job.last_activity_at,
            idle_days=idle_days,
        )
        if due <= now:
            # The listing is already past its own deadline. Close it instead of
            # arming a timer that could only fire against a dead listing.
            await self._cancel_expiry_action(session, job=job, now=now)
            return True
        payload = {
            "job_id": str(job.id),
            "start_date": job.start_date.isoformat(),
            "deadline": due.isoformat(),
            "activity_anchor": (job.last_activity_at or job.created_at).isoformat(),
        }
        superseded = True
        try:
            await scheduler.supersede(
                session,
                action_type=JOB_EXPIRE,
                entity_id=job.id,
                run_at=due,
                payload=payload,
                reason="job_reopened",
                now=now,
            )
        except scheduler.InvalidActionStateError:
            # No pending generation to supersede (it already completed, failed or
            # was cancelled): schedule a strictly newer one rather than silently
            # leaving the listing without a deadline.
            superseded = False
        if not superseded:
            generation = await scheduler_repository.latest_generation(session, JOB_EXPIRE, job.id)
            await session.flush()
            await scheduler.schedule(
                session,
                action_type=JOB_EXPIRE,
                entity_type=JOB_ENTITY,
                entity_id=job.id,
                run_at=due,
                payload=payload,
                generation=generation + 1,
            )
        return False

    async def _cancel_expiry_action(
        self, session: TransactionSession, *, job: Job, now: dt.datetime
    ) -> None:
        """Retire any live listing timer; a closed listing owns no deadline."""
        from app.modules.jobs.service import JOB_EXPIRE
        from app.modules.scheduler import service as scheduler

        try:
            await scheduler.cancel(
                session,
                action_type=JOB_EXPIRE,
                entity_id=job.id,
                reason="job_closed",
                now=now,
            )
        except scheduler.InvalidActionStateError:
            return

    async def _record_job_transition(
        self,
        session: TransactionSession,
        *,
        job: Job,
        transition: Transition,
        actor_kind: JobActorKind,
        actor_id: uuid.UUID | None,
        discriminator: str,
        reason: str,
        meta: dict[str, Any],
        now: dt.datetime,
        from_status: str,
    ) -> bool:
        """Append one immutable job-history row (replay-safe on its occurrence key)."""
        from app.modules.jobs.state import edge_for as job_edge_for

        edge = job_edge_for(transition, from_status)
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
        return await job_repository.add_status_event(session, event)

    async def _cancel_expiry(
        self,
        session: TransactionSession,
        *,
        request_id: uuid.UUID,
        now: dt.datetime,
        reason: str,
    ) -> None:
        """Retire the request's expiry generation after a terminal response."""
        from app.modules.scheduler import service as scheduler

        try:
            await scheduler.cancel(
                session,
                action_type=REQUEST_EXPIRE,
                entity_id=request_id,
                reason=reason,
                now=now,
            )
        except scheduler.InvalidActionStateError:
            # Already completed or never scheduled: nothing to retire.
            return

    async def _refresh_response_stats(
        self, session: TransactionSession, *, profile: WorkerProfile, worker_id: uuid.UUID
    ) -> None:
        """Recompute the answered-response average from authoritative rows.

        Recomputing (rather than incrementing) makes duplicate responses
        structurally unable to count twice, and an unanswered expiry structurally
        unable to enter: only rows carrying a real measurement are read.
        """
        average, _count = await repo.answered_response_average(session, worker_id=worker_id)
        await repo.set_worker_response_stats(session, worker_profile_id=profile.id, average=average)

    async def _maybe_fast_accept(
        self,
        session: TransactionSession,
        *,
        job: Job,
        request: JobRequest,
        assignment: BookingAssignment,
        now: dt.datetime,
    ) -> dict[str, Any] | None:
        """Produce the RECORD_ONLY fast-accept Honour event when all facts hold.

        Every prerequisite is re-checked by the Honour engine itself
        (:func:`app.modules.honour.service.apply_event`): acceptance inside the
        five-minute window, a confirmed booking, the assignment's payment mode and
        the per-IST-day reward limit. This method only supplies truthful evidence.
        """
        from app.db.models.enums import HonourEventType
        from app.modules.honour import events as honour_policy
        from app.modules.honour import service as honour_service

        if assignment.payment_mode != PaymentMode.RECORD_ONLY.value:
            return None
        if assignment.status not in {"booked", "in_progress", "completed"}:
            return None
        if assignment.accepted_at - request.sent_at > honour_policy.FAST_ACCEPT_WINDOW:
            # Outside the reward window: no event at all, never a zero-delta one
            # (a recorded zero would still occupy the durable identity).
            return None
        evidence = {
            "assignment_id": str(assignment.id),
            "request_id": str(request.id),
            "booking_confirmed": True,
            "payment_mode": assignment.payment_mode,
            "funding_confirmed": None,
            "payment_reference": None,
        }
        applied = await honour_service.apply_event(
            session,
            user_id=assignment.worker_id,
            role="worker",
            event_type=HonourEventType.FAST_ACCEPT,
            scope_type="assignment",
            scope_id=str(assignment.id),
            reason="fast_accept",
            actor_type="system",
            actor_id=None,
            now=now,
            settings=self.settings,
            evidence=evidence,
        )
        return {
            "event": "fast_accept",
            "requested_delta": applied.requested_delta,
            "effective_delta": applied.effective_delta,
            "score_after": applied.score_after,
            "replayed": applied.duplicate,
        }

    @staticmethod
    def _enqueue(
        session: TransactionSession,
        *,
        event_key: str,
        event_type: str,
        aggregate_type: str,
        aggregate_id: uuid.UUID,
        payload: dict[str, Any],
        now: dt.datetime,
    ) -> None:
        """Durable notification intent in the same transaction as the transition."""
        session.raw.add(
            OutboxEvent(
                event_key=event_key,
                event_type=event_type,
                aggregate_type=aggregate_type,
                aggregate_id=aggregate_id,
                payload=payload,
                next_attempt_at=now,
            )
        )

    # ------------------------------------------------------------------
    # Reading (participants only)
    # ------------------------------------------------------------------
    async def list_requests(
        self,
        session: TransactionSession,
        *,
        principal: Principal,
        role: str,
        statuses: tuple[str, ...] | None,
        before: tuple[dt.datetime, uuid.UUID] | None,
        limit: int,
    ) -> dict[str, Any]:
        """One participant's requests: incoming (worker) or outgoing (employer).

        Ordering is deterministic (``sent_at`` descending, then id) and paginated
        by keyset so a concurrent insert cannot shift a page.
        """
        now = self.clock.now()
        if role == discovery_eligibility.WORKER_ROLE:
            await self._read_worker(session, principal.user_id)
            rows = await repo.list_requests(
                session,
                worker_id=principal.user_id,
                statuses=statuses,
                before=before,
                limit=limit + 1,
            )
            direction = "incoming"
        elif role == discovery_eligibility.EMPLOYER_ROLE:
            await self._read_employer(session, principal.user_id)
            rows = await repo.list_requests(
                session,
                employer_id=principal.user_id,
                statuses=statuses,
                before=before,
                limit=limit + 1,
            )
            direction = "outgoing"
        else:  # pragma: no cover - the router validates the role parameter
            raise ValidationFailed(details={"reason": "invalid_role"})

        has_more = len(rows) > limit
        page = rows[:limit]
        items: list[dict[str, Any]] = []
        for request, job in page:
            assignment_view = await self._participant_assignment(session, request=request, now=now)
            contact = await self._authorized_contact(
                session, request=request, now=now, viewer_id=principal.user_id
            )
            items.append(
                masking.request_projection(
                    request,
                    job=job,
                    direction=direction,
                    now=now,
                    assignment=assignment_view,
                    contact_phone=contact,
                    contact_reveal_for=("employer" if role == "worker" else "worker")
                    if contact is not None
                    else None,
                )
            )
        next_keys = (page[-1][0].sent_at, page[-1][0].id) if page else None
        return {
            "items": items,
            "has_more": has_more,
            "next_keys": next_keys,
            "role": role,
            "direction": direction,
        }

    async def _read_worker(self, session: TransactionSession, user_id: uuid.UUID) -> None:
        """Reading history is always allowed; only security state is required.

        Rejection and historical access deliberately do not require current
        discovery eligibility (Part M6, D-12-06): a worker whose availability
        lapsed or whose browsing is disabled must still see and answer what was
        already offered to them.
        """
        user = await session.scalar(select(User).where(User.id == user_id))
        if user is None or user.deleted_at is not None or user.status == "deleted":
            raise Forbidden(details={"reason": "account_unavailable"})

    async def _read_employer(self, session: TransactionSession, user_id: uuid.UUID) -> None:
        """Outgoing history needs no live employer eligibility, only an account."""
        await self._read_worker(session, user_id)

    def _day_start(self, now: dt.datetime) -> dt.datetime:
        start, _end = _ist_day_window(now)
        return start

    async def _participant_assignment(
        self, session: TransactionSession, *, request: JobRequest, now: dt.datetime
    ) -> dict[str, Any] | None:
        assignment = await repo.assignment_for_request(
            session, job_id=request.job_id, worker_id=request.worker_id
        )
        if assignment is None:
            return None
        return masking.assignment_view(
            assignment_status=assignment.status,
            payment_mode=assignment.payment_mode,
            terms=assignment.terms_snapshot,
            accepted_at=assignment.accepted_at,
        )

    async def _authorized_contact(
        self,
        session: TransactionSession,
        *,
        request: JobRequest,
        now: dt.datetime,
        viewer_id: uuid.UUID,
    ) -> str | None:
        """The counterparty phone number, only at the authorized booking stage.

        Authorization is the live assignment row, not the job's status string and
        never a client assertion. A pending, rejected, withdrawn or expired request
        therefore discloses nothing, and a completed or cancelled assignment does
        not re-reveal current contact details through this read path.
        """
        assignment = await repo.assignment_for_request(
            session, job_id=request.job_id, worker_id=request.worker_id
        )
        if assignment is None or assignment.status not in masking.CONTACT_REVEAL_ASSIGNMENT_STATES:
            return None
        counterparty_id = (
            request.employer_id if viewer_id == request.worker_id else request.worker_id
        )
        if viewer_id not in {request.worker_id, request.employer_id}:
            return None
        from app.db.models.identity import User

        phone = await session.scalar(select(User.phone_e164).where(User.id == counterparty_id))
        return str(phone) if phone is not None else None


__all__ = [
    "CANCELLABLE_JOB_STATES",
    "REQUEST_ENTITY",
    "REQUEST_EXPIRE",
    "REQUEST_TTL_KEY",
    "EscrowUnavailableError",
    "Principal",
    "RequestConflict",
    "RequestNotAvailableError",
    "RequestService",
    "WorkerBusy",
    "WorkersNotEligible",
    "first_shift_not_started",
    "offered_payment_mode",
    "preferred_payment_mode",
    "reopenable",
    "request_deadline",
]
