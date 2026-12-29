"""Prompt 18 admin console operations routes (G8): dashboard, users, jobs,
force-close, reports, risk flags, data requests, audit log, ledger and
payments-console reads. Mutations run through the HTTP idempotency wrapper
and the audited cores in ``operations``; reads are role-gated by the D-18-A/G
permission matrix (deny by default, unknown roles/permissions denied).
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict, Forbidden, NotFound, ValidationFailed
from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.logging import get_logger
from app.core.ratelimit import DEFAULT_POLICIES
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.disputes import Dispute
from app.db.models.identity import (
    AdminUser,
    ApprovalRequest,
    EmployerProfile,
    User,
    UserRoleAssignment,
    VerificationDocument,
    WorkerProfile,
)
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.payments import (
    EscrowTranche,
    LedgerEntry,
    LedgerGroup,
    PaymentOperation,
    ReconciliationItem,
)
from app.db.models.trust_ops import (
    AISuggestion,
    AuditLog,
    DataRequest,
    HonourAppeal,
    HonourEvent,
    NotificationDelivery,
    RiskFlag,
    ScheduledAction,
    UserReport,
)
from app.modules.admin_auth.audit import audit
from app.modules.admin_auth.permissions import (
    AUDIT_READ,
    DASHBOARD_READ,
    DATA_REQUESTS_MANAGE,
    DISPUTES_READ,
    JOBS_FORCE_CLOSE,
    JOBS_READ,
    PAYMENTS,
    PAYMENTS_READ,
    REVIEW,
    RISK_MANAGE,
    RISK_READ,
    ROLE_PERMISSIONS,
    USERS_DELETE,
    USERS_MODERATE,
    USERS_READ,
)
from app.modules.admin_auth.router import authorized
from app.modules.admin_auth.service import Principal
from app.modules.admin_console import operations

router = APIRouter(prefix="/admin", tags=["admin operations"])
logger = get_logger(__name__)

DashboardRead = Annotated[Principal, Depends(authorized(DASHBOARD_READ))]
UsersRead = Annotated[Principal, Depends(authorized(USERS_READ))]
UsersModerate = Annotated[Principal, Depends(authorized(USERS_MODERATE))]
UsersModerateRecent = Annotated[Principal, Depends(authorized(USERS_MODERATE, recent=True))]
UsersDelete = Annotated[Principal, Depends(authorized(USERS_DELETE, recent=True))]
JobsRead = Annotated[Principal, Depends(authorized(JOBS_READ))]
JobsModerateRecent = Annotated[Principal, Depends(authorized(JOBS_FORCE_CLOSE, recent=True))]
RiskRead = Annotated[Principal, Depends(authorized(RISK_READ))]
RiskManage = Annotated[Principal, Depends(authorized(RISK_MANAGE))]
RiskManageRecent = Annotated[Principal, Depends(authorized(RISK_MANAGE, recent=True))]
DataRequestsManage = Annotated[Principal, Depends(authorized(DATA_REQUESTS_MANAGE))]
AuditRead = Annotated[Principal, Depends(authorized(AUDIT_READ))]
AuditExportRecent = Annotated[Principal, Depends(authorized(AUDIT_READ, recent=True))]
PaymentsRead = Annotated[Principal, Depends(authorized(PAYMENTS_READ))]
PaymentsManageRecent = Annotated[Principal, Depends(authorized(PAYMENTS, recent=True))]
AiRead = Annotated[Principal, Depends(authorized(REVIEW))]
SupportQueueRead = Annotated[Principal, Depends(authorized())]

#: E-16 Option A consolidated support queue: item kind -> read permission
#: gating its visibility for the calling admin role.
_SUPPORT_QUEUE_PERMISSIONS = {
    "safety_report": USERS_READ,
    "dispute": DISPUTES_READ,
    "data_request": DATA_REQUESTS_MANAGE,
    "honour_appeal": REVIEW,
    "risk_flag": RISK_READ,
}
Key = Annotated[str | None, Header(alias="Idempotency-Key")]

#: Dashboard cache TTL (spec: 30-60 seconds), measured on the injected clock.
DASHBOARD_CACHE_SECONDS = 45
_OPEN_DISPUTE_STATUSES = ("OPEN", "AWAITING_RESPONSE", "UNDER_REVIEW", "ESCALATED")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReasonBody(StrictModel):
    reason: str = Field(min_length=1, max_length=2000)


class ReconDispositionBody(StrictModel):
    disposition: Literal["acknowledged", "investigated", "resolved"]
    reason: str = Field(min_length=1, max_length=2000)


class ForceCloseBody(StrictModel):
    reason: str = Field(min_length=1, max_length=2000)
    settlement_mode: Literal["policy", "refund_all"] = "policy"


class ReportDecision(StrictModel):
    status: Literal["reviewed", "resolved", "dismissed"]
    reason: str = Field(min_length=1, max_length=2000)


class RiskFlagDecision(StrictModel):
    status: Literal["reviewed", "dismissed"]
    reason: str = Field(min_length=1, max_length=2000)


class DataRequestUpdate(StrictModel):
    # §3C: Prompt 18 owns only the start-processing transition. Completion,
    # rejection, export generation and deletion belong to Prompt 20; a
    # request asking for them is a validation error, not a silent no-op.
    status: Literal["in_progress"]
    notes: str | None = Field(default=None, max_length=2000)


async def _mutate(
    request: Request,
    principal: Principal,
    key: str | None,
    body: Any,
    route: str,
    work: Callable[[TransactionSession], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """HTTP idempotency wrapper (same contract as admin_console.router.mutate)."""
    context = IdempotencyContext(
        key=validate_key(key),
        scope=principal.actor,
        route=route,
        request_hash=request_fingerprint(
            scope=principal.actor,
            method=request.method,
            route=route,
            path_params=request.path_params,
            body=body,
        ),
    )

    async def operation(session: AsyncSession) -> EndpointResult:
        return EndpointResult(status_code=200, body=await work(TransactionSession(session)))

    result = await context.execute(
        store=request.app.state.idempotency_store,
        sessionmaker=request.app.state.sessionmaker,
        work=operation,
        settings=request.app.state.settings,
        clock=request.app.state.clock,
    )
    return dict(result.body)


def _mask_phone(phone_e164: str) -> str:
    return "+91••••••" + phone_e164[-4:]


async def _count(session: Any, stmt: Any) -> int:
    return int(await session.scalar(stmt) or 0)


# ---------------------------------------------------------------------------
# Dashboard (G8 GET /admin/stats; /admin/dashboard is the Prompt 18 alias)
# ---------------------------------------------------------------------------


@router.get("/dashboard")
@router.get("/stats")
async def dashboard(request: Request, principal: DashboardRead) -> dict[str, Any]:
    """Dashboard aggregates (G8), cached 45s in shared Redis (§11).

    The cache key is isolated per admin role so one role's snapshot can
    never be served to another; the payload is recomputed fresh whenever
    Redis is unavailable (the cache is an optimization, never a data
    source). TTL is wall-clock Redis expiry, orthogonal to the injected
    application clock that stamps ``generated_at``.
    """
    now: dt.datetime = request.app.state.clock.now()
    redis_client = getattr(request.app.state, "redis", None)
    cache_key: str | None = None
    if redis_client is not None:
        async with UnitOfWork(request.app.state.sessionmaker) as uow:
            role = await uow.session.scalar(
                select(AdminUser.role).where(AdminUser.id == principal.actor)
            )
        if role is None:
            raise Forbidden()
        cache_key = f"mokama:admin:dashboard:v1:{role}"
        cached_raw: Any = None
        try:
            cached_raw = await redis_client.get(cache_key)
        except Exception:  # cache unavailable: fall through to fresh compute
            logger.warning("dashboard cache read failed; computing fresh")
            cached_raw = None
        if cached_raw is not None:
            try:
                return dict(json.loads(cached_raw))
            except (TypeError, ValueError):
                # Corrupt entry: recompute and overwrite below.
                logger.warning("dashboard cache entry corrupt; recomputing")
    from app.modules.payments.admin import stuck as stuck_payments

    week_ago = now - dt.timedelta(days=7)
    month_ago = now - dt.timedelta(days=30)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        session = uow.session
        users_by_status = {
            str(status): int(count)
            for status, count in (
                await session.execute(
                    select(User.status, func.count(User.id)).group_by(User.status)
                )
            ).all()
        }
        jobs_by_status = {
            str(status): int(count)
            for status, count in (
                await session.execute(select(Job.status, func.count(Job.id)).group_by(Job.status))
            ).all()
        }
        approvals_submitted = await _count(
            session,
            select(func.count(ApprovalRequest.id)).where(ApprovalRequest.state == "submitted"),
        )
        approvals_overdue = await _count(
            session,
            select(func.count(ApprovalRequest.id)).where(
                ApprovalRequest.state == "submitted", ApprovalRequest.due_at <= now
            ),
        )
        disputes_open = await _count(
            session,
            select(func.count(Dispute.id)).where(Dispute.status.in_(_OPEN_DISPUTE_STATUSES)),
        )
        disputes_overdue = await _count(
            session,
            select(func.count(Dispute.id)).where(
                Dispute.status.in_(_OPEN_DISPUTE_STATUSES),
                Dispute.sla_due_at.is_not(None),
                Dispute.sla_due_at <= now,
            ),
        )
        escrow_held = int(
            await session.scalar(
                select(
                    func.coalesce(
                        func.sum(
                            EscrowTranche.amount_paise
                            - EscrowTranche.released_to_worker_paise
                            - EscrowTranche.refunded_to_employer_paise
                        ),
                        0,
                    )
                ).where(
                    EscrowTranche.status.in_(
                        (
                            "FUNDED",
                            "RELEASING",
                            "REFUNDING",
                            "PARTIALLY_RELEASED",
                            "ON_HOLD_DISPUTE",
                        )
                    )
                )
            )
            or 0
        )

        async def _confirmed(kind: str, since: dt.datetime) -> int:
            return int(
                await session.scalar(
                    select(
                        func.coalesce(func.sum(PaymentOperation.confirmed_amount_paise), 0)
                    ).where(
                        PaymentOperation.kind == kind,
                        PaymentOperation.status == "CONFIRMED",
                        PaymentOperation.confirmed_at >= since,
                    )
                )
                or 0
            )

        scheduler_overdue = await _count(
            session,
            select(func.count(ScheduledAction.id)).where(
                ScheduledAction.status == "pending", ScheduledAction.run_at <= now
            ),
        )
        scheduler_failed = await _count(
            session,
            select(func.count(ScheduledAction.id)).where(ScheduledAction.status == "failed"),
        )
        oldest_overdue = await session.scalar(
            select(func.min(ScheduledAction.run_at)).where(
                ScheduledAction.status == "pending", ScheduledAction.run_at <= now
            )
        )
        failed_notifications = await _count(
            session,
            select(func.count(NotificationDelivery.id)).where(
                NotificationDelivery.status == "failed"
            ),
        )
        reports_open = await _count(
            session, select(func.count(UserReport.id)).where(UserReport.status == "open")
        )
        risk_flags_open = await _count(
            session, select(func.count(RiskFlag.id)).where(RiskFlag.status == "open")
        )
        data_requests_pending = await _count(
            session,
            select(func.count(DataRequest.id)).where(
                DataRequest.status.in_(("requested", "in_progress"))
            ),
        )
        stuck_count = len(await stuck_payments(session, now=now))
        ai_rows = (
            await session.execute(
                select(
                    AISuggestion.feature,
                    func.count(AISuggestion.id),
                    func.coalesce(func.sum(AISuggestion.cost_estimate_paise), 0),
                )
                .where(AISuggestion.created_at >= month_ago)
                .group_by(AISuggestion.feature)
            )
        ).all()
        payload: dict[str, Any] = {
            "generated_at": now.isoformat(),
            "cache_ttl_seconds": DASHBOARD_CACHE_SECONDS,
            "users_total": sum(users_by_status.values()),
            "users_by_status": users_by_status,
            "jobs_open": jobs_by_status.get("OPEN", 0),
            "jobs_by_status": jobs_by_status,
            "disputes_open": disputes_open,
            "disputes_overdue": disputes_overdue,
            "approvals_submitted": approvals_submitted,
            "approvals_overdue": approvals_overdue,
            "reports_open": reports_open,
            "risk_flags_open": risk_flags_open,
            "data_requests_pending": data_requests_pending,
            "stuck_payments": stuck_count,
            "escrow_held_paise": escrow_held,
            "released_paise_7d": await _confirmed("RELEASE", week_ago),
            "released_paise_30d": await _confirmed("RELEASE", month_ago),
            "refunded_paise_7d": await _confirmed("REFUND", week_ago),
            "refunded_paise_30d": await _confirmed("REFUND", month_ago),
            "scheduler_pending_overdue": scheduler_overdue,
            "scheduler_failed": scheduler_failed,
            "scheduler_oldest_overdue_at": oldest_overdue.isoformat() if oldest_overdue else None,
            "failed_notifications": failed_notifications,
            "ai_usage_30d": {
                "requests": sum(int(r[1]) for r in ai_rows),
                "cost_paise": sum(int(r[2] or 0) for r in ai_rows),
                "by_feature": {
                    str(r[0]): {"requests": int(r[1]), "cost_paise": int(r[2] or 0)}
                    for r in ai_rows
                },
            },
            "queue_sizes": {
                "approvals_submitted": approvals_submitted,
                "approvals_overdue": approvals_overdue,
                "disputes_open": disputes_open,
                "disputes_overdue": disputes_overdue,
                "reports_open": reports_open,
                "risk_flags_open": risk_flags_open,
                "data_requests_pending": data_requests_pending,
                "stuck_payments": stuck_count,
                "failed_notifications": failed_notifications,
                "scheduler_pending_overdue": scheduler_overdue,
                "scheduler_failed": scheduler_failed,
            },
        }
    if cache_key is not None and redis_client is not None:
        try:
            await redis_client.setex(cache_key, DASHBOARD_CACHE_SECONDS, json.dumps(payload))
        except Exception:  # best-effort: serving fresh data beats failing
            logger.warning("dashboard cache write failed")
    return dict(payload)


@router.get("/ai/usage")
async def ai_usage(
    request: Request,
    _principal: AiRead,
    window_days: int = Query(default=30, ge=1, le=365),
) -> dict[str, Any]:
    now: dt.datetime = request.app.state.clock.now()
    since = now - dt.timedelta(days=window_days)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        rows = (
            await uow.session.execute(
                select(
                    AISuggestion.feature,
                    func.count(AISuggestion.id),
                    func.coalesce(func.sum(AISuggestion.cost_estimate_paise), 0),
                )
                .where(AISuggestion.created_at >= since)
                .group_by(AISuggestion.feature)
                .order_by(AISuggestion.feature)
            )
        ).all()
    return {
        "window_days": window_days,
        "total_requests": sum(int(r[1]) for r in rows),
        "total_cost_paise": sum(int(r[2] or 0) for r in rows),
        "by_feature": [
            {"feature": str(r[0]), "requests": int(r[1]), "cost_paise": int(r[2] or 0)}
            for r in rows
        ],
    }


# ---------------------------------------------------------------------------
# Users (G8 moderator+; delete super_admin)
# ---------------------------------------------------------------------------


@router.get("/users")
async def list_users(
    request: Request,
    principal: UsersRead,
    status: str | None = Query(default=None),
    role: str | None = Query(default=None),
    search: str | None = Query(default=None, max_length=100),
    # §14A: exactly four numeric suffix digits. Fewer/more digits, full
    # numbers, wildcards and any non-digit input fail validation (422)
    # before this handler runs; the raw suffix is never audited or logged.
    phone_suffix: str | None = Query(default=None, pattern=r"^[0-9]{4}$"),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    if phone_suffix is not None:
        # Centralized rate limiting (§14A), per-admin actor scope, fail closed.
        await request.app.state.rate_limiter.enforce(
            DEFAULT_POLICIES["admin_phone_search"],
            f"admin:{principal.actor}",
        )
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        stmt = (
            select(User, WorkerProfile.full_name, EmployerProfile.display_name)
            .outerjoin(WorkerProfile, WorkerProfile.user_id == User.id)
            .outerjoin(EmployerProfile, EmployerProfile.user_id == User.id)
            .order_by(User.created_at.desc())
            .limit(limit + 1)
        )
        if status is not None:
            stmt = stmt.where(User.status == status)
        if phone_suffix is not None:
            stmt = stmt.where(User.phone_e164.like(f"%{phone_suffix}"))
        if search is not None:
            # Literal substring search: LIKE metacharacters in the needle are
            # escaped so %/_ act as data, never as wildcards (§14A).
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            needle = f"%{escaped}%"
            stmt = stmt.where(
                WorkerProfile.full_name.ilike(needle, escape="\\")
                | EmployerProfile.display_name.ilike(needle, escape="\\")
            )
        if role is not None:
            stmt = stmt.where(
                User.id.in_(
                    select(UserRoleAssignment.user_id).where(UserRoleAssignment.role == role)
                )
            )
        fetched = (await uow.session.execute(stmt)).all()
        has_more = len(fetched) > limit
        rows = fetched[:limit]
        if phone_suffix is not None:
            # Actor-attributed audit (§14A): search type + authorized result
            # count only. The raw suffix never enters the audit snapshot.
            audit(
                uow.session,
                actor=principal.actor,
                action="admin.users_phone_search",
                entity="user",
                target=principal.actor,
                now=request.app.state.clock.now(),
                after={
                    "search_type": "phone_suffix",
                    "result_count": len(rows),
                    "has_more": has_more,
                },
            )
        result = {
            "items": [
                {
                    "id": str(user.id),
                    "status": user.status,
                    "phone_masked": _mask_phone(user.phone_e164),
                    "name": worker_name or employer_name,
                    "language": user.language,
                    "email_verified": user.email is not None and user.email_verified_at is not None,
                    "created_at": user.created_at.isoformat(),
                }
                for user, worker_name, employer_name in rows
            ],
            "has_more": has_more,
        }
    return result


@router.get("/users/{user_id}")
async def user_detail(user_id: uuid.UUID, request: Request, principal: UsersRead) -> dict[str, Any]:
    now: dt.datetime = request.app.state.clock.now()
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        user = await uow.session.scalar(select(User).where(User.id == user_id))
        if user is None:
            raise NotFound()
        worker = await uow.session.scalar(
            select(WorkerProfile).where(WorkerProfile.user_id == user_id)
        )
        employer = await uow.session.scalar(
            select(EmployerProfile).where(EmployerProfile.user_id == user_id)
        )
        roles = list(
            (
                await uow.session.execute(
                    select(UserRoleAssignment).where(UserRoleAssignment.user_id == user_id)
                )
            )
            .scalars()
            .all()
        )
        documents = list(
            (
                await uow.session.execute(
                    select(VerificationDocument)
                    .where(VerificationDocument.user_id == user_id)
                    .order_by(VerificationDocument.created_at.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        honour_events = list(
            (
                await uow.session.execute(
                    select(HonourEvent)
                    .where(HonourEvent.user_id == user_id)
                    .order_by(HonourEvent.sequence_no.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        posted_jobs = list(
            (
                await uow.session.execute(
                    select(Job.id, Job.status, Job.title)
                    .where(Job.employer_id == user_id)
                    .order_by(Job.created_at.desc())
                    .limit(20)
                )
            ).all()
        )
        assignments = list(
            (
                await uow.session.execute(
                    select(BookingAssignment)
                    .where(
                        (BookingAssignment.worker_id == user_id)
                        | (BookingAssignment.employer_id == user_id)
                    )
                    .order_by(BookingAssignment.created_at.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        disputes = list(
            (
                await uow.session.execute(
                    select(Dispute.id, Dispute.status, Dispute.kind, Dispute.category)
                    .where((Dispute.raised_by == user_id) | (Dispute.against_user_id == user_id))
                    .order_by(Dispute.created_at.desc())
                    .limit(20)
                )
            ).all()
        )
        flags = list(
            (
                await uow.session.execute(
                    select(RiskFlag)
                    .where(RiskFlag.user_id == user_id)
                    .order_by(RiskFlag.score.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        # Audited access: every detail read leaves an append-only audit row.
        audit(
            uow.session,
            actor=principal.actor,
            action="admin.user_detail_read",
            entity="user",
            target=user_id,
            now=now,
        )
        result = {
            "id": str(user.id),
            "status": user.status,
            "status_reason": user.status_reason,
            "phone_masked": _mask_phone(user.phone_e164),
            "phone_verified": user.phone_verified_at is not None,
            "language": user.language,
            "deleted_at": user.deleted_at.isoformat() if user.deleted_at else None,
            "roles": [{"role": r.role, "role_status": r.role_status} for r in roles],
            "worker_profile": (
                {
                    "full_name": worker.full_name,
                    "honour_score": int(worker.honour_score),
                    "verification_level": int(worker.verification_level),
                }
                if worker is not None
                else None
            ),
            "employer_profile": (
                {
                    "display_name": employer.display_name,
                    "honour_score": int(employer.honour_score),
                    "verification_level": int(employer.verification_level),
                }
                if employer is not None
                else None
            ),
            "documents": [
                {
                    "id": str(d.id),
                    "role": d.role,
                    "doc_type": d.doc_type,
                    "status": d.status,
                    "created_at": d.created_at.isoformat(),
                }
                for d in documents
            ],
            "honour_events": [
                {
                    "id": str(e.id),
                    "event_type": e.event_type,
                    "effective_delta": int(e.effective_delta),
                    "score_after": int(e.score_after),
                    "sequence_no": int(e.sequence_no),
                    "created_at": e.created_at.isoformat(),
                }
                for e in honour_events
            ],
            "jobs_posted": [{"id": str(j[0]), "status": j[1], "title": j[2]} for j in posted_jobs],
            "assignments": [
                {
                    "id": str(a.id),
                    "job_id": str(a.job_id),
                    "status": a.status,
                    "payment_mode": a.payment_mode,
                    "worker_id": str(a.worker_id),
                    "employer_id": str(a.employer_id),
                }
                for a in assignments
            ],
            "disputes": [
                {"id": str(d[0]), "status": d[1], "kind": d[2], "category": d[3]} for d in disputes
            ],
            "risk_flags": [
                {
                    "id": str(f.id),
                    "flag_type": f.flag_type,
                    "score": int(f.score),
                    "status": f.status,
                }
                for f in flags
            ],
        }
    return result


@router.post("/users/{user_id}/suspend")
async def suspend_user(
    user_id: uuid.UUID,
    body: ReasonBody,
    request: Request,
    principal: UsersModerateRecent,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        return await operations.suspend_user(
            session,
            actor=principal.actor,
            user_id=user_id,
            reason=body.reason.strip(),
            now=request.app.state.clock.now(),
        )

    return await _mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.users.suspend", work
    )


@router.post("/users/{user_id}/restore")
async def restore_user(
    user_id: uuid.UUID,
    body: ReasonBody,
    request: Request,
    principal: UsersModerateRecent,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        return await operations.restore_user(
            session,
            actor=principal.actor,
            user_id=user_id,
            reason=body.reason.strip(),
            now=request.app.state.clock.now(),
        )

    return await _mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.users.restore", work
    )


@router.post("/users/{user_id}/delete")
async def delete_user(
    user_id: uuid.UUID,
    body: ReasonBody,
    request: Request,
    principal: UsersDelete,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        return await operations.delete_user(
            session,
            actor=principal.actor,
            user_id=user_id,
            reason=body.reason.strip(),
            now=request.app.state.clock.now(),
        )

    return await _mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.users.delete", work
    )


# ---------------------------------------------------------------------------
# Jobs (G8 moderator+)
# ---------------------------------------------------------------------------


@router.get("/jobs")
async def list_jobs(
    request: Request,
    _principal: JobsRead,
    status: str | None = Query(default=None),
    is_hidden: bool | None = Query(default=None),
    employer_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        stmt = select(Job).order_by(Job.created_at.desc()).limit(limit)
        if status is not None:
            stmt = stmt.where(Job.status == status)
        if is_hidden is not None:
            stmt = stmt.where(Job.is_hidden.is_(is_hidden))
        if employer_id is not None:
            stmt = stmt.where(Job.employer_id == employer_id)
        rows = (await uow.session.execute(stmt)).scalars().all()
        result = {
            "items": [
                {
                    "id": str(j.id),
                    "code": j.code,
                    "title": j.title,
                    "status": j.status,
                    "is_hidden": bool(j.is_hidden),
                    "employer_id": str(j.employer_id),
                    "created_at": j.created_at.isoformat(),
                }
                for j in rows
            ]
        }
    return result


@router.get("/jobs/{job_id}")
async def job_detail(job_id: uuid.UUID, request: Request, _principal: JobsRead) -> dict[str, Any]:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        job = await uow.session.scalar(select(Job).where(Job.id == job_id))
        if job is None:
            raise NotFound()
        assignments = list(
            (
                await uow.session.execute(
                    select(BookingAssignment)
                    .where(BookingAssignment.job_id == job_id)
                    .order_by(BookingAssignment.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        assignment_ids = [a.id for a in assignments]
        tranches = (
            list(
                (
                    await uow.session.execute(
                        select(EscrowTranche).where(EscrowTranche.assignment_id.in_(assignment_ids))
                    )
                )
                .scalars()
                .all()
            )
            if assignment_ids
            else []
        )
        result = {
            "id": str(job.id),
            "code": job.code,
            "title": job.title,
            "status": job.status,
            "is_hidden": bool(job.is_hidden),
            "employer_id": str(job.employer_id),
            "cancelled_by": job.cancelled_by,
            "cancel_reason": job.cancel_reason,
            "assignments": [
                {
                    "id": str(a.id),
                    "status": a.status,
                    "payment_mode": a.payment_mode,
                    "worker_id": str(a.worker_id),
                    "employer_id": str(a.employer_id),
                }
                for a in assignments
            ],
            "tranches": [
                {
                    "id": str(t.id),
                    "assignment_id": str(t.assignment_id),
                    "kind": t.kind,
                    "status": t.status,
                    "amount_paise": int(t.amount_paise),
                    "released_paise": int(t.released_to_worker_paise),
                    "refunded_paise": int(t.refunded_to_employer_paise),
                }
                for t in tranches
            ],
        }
    return result


@router.post("/jobs/{job_id}/hide")
async def hide_job(
    job_id: uuid.UUID,
    body: ReasonBody,
    request: Request,
    principal: JobsModerateRecent,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        return await operations.set_job_hidden(
            session,
            actor=principal.actor,
            job_id=job_id,
            hidden=True,
            reason=body.reason.strip(),
            now=request.app.state.clock.now(),
        )

    return await _mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.jobs.hide", work
    )


@router.post("/jobs/{job_id}/unhide")
async def unhide_job(
    job_id: uuid.UUID,
    body: ReasonBody,
    request: Request,
    principal: JobsModerateRecent,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        return await operations.set_job_hidden(
            session,
            actor=principal.actor,
            job_id=job_id,
            hidden=False,
            reason=body.reason.strip(),
            now=request.app.state.clock.now(),
        )

    return await _mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.jobs.unhide", work
    )


@router.post("/jobs/{job_id}/force-close")
async def force_close_job(
    job_id: uuid.UUID,
    body: ForceCloseBody,
    request: Request,
    principal: JobsModerateRecent,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        return await operations.force_close_propose(
            session,
            actor=principal.actor,
            job_id=job_id,
            reason=body.reason.strip(),
            mode=body.settlement_mode,
            now=request.app.state.clock.now(),
            settings=request.app.state.settings_service,
        )

    return await _mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.jobs.force_close", work
    )


@router.post("/jobs/{job_id}/force-close/approvals/{approval_id}/{action}")
async def force_close_decision(
    job_id: uuid.UUID,
    approval_id: uuid.UUID,
    action: Literal["approve", "reject", "execute"],
    body: ForceCloseBody,
    request: Request,
    principal: JobsModerateRecent,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        result = await operations.force_close_decision(
            session,
            actor=principal.actor,
            approval_id=approval_id,
            action=action,
            reason=body.reason.strip(),
            mode=body.settlement_mode,
            now=request.app.state.clock.now(),
            settings=request.app.state.settings_service,
        )
        return {"job_id": str(job_id), **result}

    return await _mutate(
        request,
        principal,
        idempotency_key,
        body.model_dump(),
        "admin.jobs.force_close_decision",
        work,
    )


@router.get("/jobs/{job_id}/ledger")
async def job_ledger(
    job_id: uuid.UUID,
    request: Request,
    _principal: PaymentsRead,
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        job = await uow.session.scalar(select(Job.id).where(Job.id == job_id))
        if job is None:
            raise NotFound()
        tranche_ids = list(
            (
                await uow.session.execute(
                    select(EscrowTranche.id)
                    .join(BookingAssignment, BookingAssignment.id == EscrowTranche.assignment_id)
                    .where(BookingAssignment.job_id == job_id)
                )
            )
            .scalars()
            .all()
        )
        if not tranche_ids:
            return {"job_id": str(job_id), "groups": [], "entries": []}
        groups = list(
            (
                await uow.session.execute(
                    select(LedgerGroup)
                    .where(LedgerGroup.tranche_id.in_(tranche_ids))
                    .order_by(LedgerGroup.occurred_at)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        entries = list(
            (
                await uow.session.execute(
                    select(LedgerEntry)
                    .where(LedgerEntry.tranche_id.in_(tranche_ids))
                    .order_by(LedgerEntry.entry_group_id, LedgerEntry.line_no)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        result = {
            "job_id": str(job_id),
            "groups": [
                {
                    "id": str(g.id),
                    "tranche_id": str(g.tranche_id),
                    "phase": g.phase,
                    "status": g.status,
                    "reason": g.reason,
                    "occurred_at": g.occurred_at.isoformat(),
                }
                for g in groups
            ],
            "entries": [
                {
                    "id": str(e.id),
                    "group_id": str(e.entry_group_id),
                    "tranche_id": str(e.tranche_id),
                    "account": e.account,
                    "direction": e.direction,
                    "amount_paise": int(e.amount_paise),
                    "line_no": int(e.line_no),
                }
                for e in entries
            ],
        }
    return result


# ---------------------------------------------------------------------------
# Safety reports queue (D-18-E)
# ---------------------------------------------------------------------------


@router.get("/reports")
async def list_reports(
    request: Request,
    principal: UsersRead,
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        # E-14 reporter privacy: the reporter identity is visible only to
        # USERS_MODERATE holders; read-only triage roles see the report
        # without it.
        caller_role = await uow.session.scalar(
            select(AdminUser.role).where(AdminUser.id == principal.actor)
        )
        caller_grants = ROLE_PERMISSIONS.get(str(caller_role or ""), frozenset())
        reveal_reporter = USERS_MODERATE in caller_grants
        stmt = select(UserReport).order_by(UserReport.created_at.desc()).limit(limit)
        if status is not None:
            stmt = stmt.where(UserReport.status == status)
        rows = (await uow.session.execute(stmt)).scalars().all()
        result = {
            "items": [
                {
                    "id": str(r.id),
                    "reporter_user_id": str(r.reporter_user_id) if reveal_reporter else None,
                    "subject_user_id": str(r.subject_user_id),
                    "job_id": str(r.job_id) if r.job_id else None,
                    "assignment_id": str(r.assignment_id) if r.assignment_id else None,
                    "category": r.category,
                    "urgent": r.urgent,
                    "status": r.status,
                    "reviewed_by": str(r.reviewed_by) if r.reviewed_by else None,
                    "reason": r.reason,
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ]
        }
    return result


@router.post("/reports/{report_id}/resolve")
async def resolve_report(
    report_id: uuid.UUID,
    body: ReportDecision,
    request: Request,
    principal: UsersModerate,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        row = await session.scalar(
            select(UserReport).where(UserReport.id == report_id).with_for_update()
        )
        if row is None:
            raise NotFound()
        before = row.status
        row.status = body.status
        row.reason = body.reason.strip()
        row.reviewed_by = principal.actor
        audit(
            session,
            actor=principal.actor,
            action="admin.user_report_resolved",
            entity="user_report",
            target=report_id,
            now=request.app.state.clock.now(),
            reason=body.reason.strip(),
            before={"status": before},
            after={"status": body.status},
        )
        await session.flush()
        return {
            "id": str(row.id),
            "status": row.status,
            "reviewed_by": str(row.reviewed_by) if row.reviewed_by else None,
            "reason": row.reason,
        }

    return await _mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.reports.resolve", work
    )


# ---------------------------------------------------------------------------
# Risk flags
# ---------------------------------------------------------------------------


@router.get("/risk-flags")
async def list_risk_flags(
    request: Request,
    _principal: RiskRead,
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        stmt = select(RiskFlag).order_by(RiskFlag.score.desc()).limit(limit)
        if status is not None:
            stmt = stmt.where(RiskFlag.status == status)
        rows = (await uow.session.execute(stmt)).scalars().all()
        result = {
            "items": [
                {
                    "id": str(r.id),
                    "user_id": str(r.user_id),
                    "flag_type": r.flag_type,
                    "score": int(r.score),
                    "status": r.status,
                    "reviewed_by": str(r.reviewed_by) if r.reviewed_by else None,
                    "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
                }
                for r in rows
            ]
        }
    return result


@router.post("/risk-flags/{flag_id}/review")
async def review_risk_flag(
    flag_id: uuid.UUID,
    body: RiskFlagDecision,
    request: Request,
    principal: RiskManage,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        now: dt.datetime = request.app.state.clock.now()
        row = await session.scalar(select(RiskFlag).where(RiskFlag.id == flag_id).with_for_update())
        if row is None:
            raise NotFound()
        # E-5 transition contract: reviewed only from open; dismissal from
        # open/reviewed/escalated. Anything else is a concurrent-decision
        # conflict, never a silent overwrite.
        if body.status == "reviewed" and row.status != "open":
            raise Conflict(details={"reason": "risk_flag_not_open"})
        if body.status == "dismissed" and row.status not in {
            "open",
            "reviewed",
            "escalated",
        }:
            raise Conflict(details={"reason": "risk_flag_terminal"})
        previous = row.status
        row.status = body.status
        row.reviewed_by = principal.actor
        row.reviewed_at = now
        audit(
            session,
            actor=principal.actor,
            action="admin.risk_flag_reviewed",
            entity="risk_flag",
            target=flag_id,
            now=now,
            reason=body.reason.strip(),
            before={"status": previous},
            after={"status": body.status, "flag_type": row.flag_type},
        )
        await session.flush()
        return {
            "id": str(row.id),
            "status": row.status,
            "reviewed_by": str(row.reviewed_by) if row.reviewed_by else None,
            "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        }

    return await _mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.risk_flags.review", work
    )


@router.post("/risk-flags/{flag_id}/escalate")
async def escalate_risk_flag(
    flag_id: uuid.UUID,
    body: ReasonBody,
    request: Request,
    principal: RiskManageRecent,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        now: dt.datetime = request.app.state.clock.now()
        row = await session.scalar(select(RiskFlag).where(RiskFlag.id == flag_id).with_for_update())
        if row is None:
            raise NotFound()
        # E-5 Option B: escalation persists the explicit escalated status.
        # It never suspends the account, never touches Honour or money;
        # suspension remains a separate authorized action
        # (POST /admin/users/{id}/suspend) linked by the operator.
        if row.status not in {"open", "reviewed"}:
            raise Conflict(details={"reason": "risk_flag_not_escalatable"})
        previous = row.status
        row.status = "escalated"
        row.reviewed_by = principal.actor
        row.reviewed_at = now
        audit(
            session,
            actor=principal.actor,
            action="admin.risk_flag_escalated",
            entity="risk_flag",
            target=flag_id,
            now=now,
            reason=body.reason.strip(),
            before={"status": previous},
            after={"status": "escalated", "flag_type": row.flag_type},
        )
        await session.flush()
        return {
            "id": str(flag_id),
            "status": row.status,
            "previous_status": previous,
            "user_id": str(row.user_id),
        }

    return await _mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.risk_flags.escalate", work
    )


# ---------------------------------------------------------------------------
# Data requests queue (Prompt 20 completes processing)
# ---------------------------------------------------------------------------


@router.get("/data-requests")
async def list_data_requests(
    request: Request,
    _principal: DataRequestsManage,
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        stmt = select(DataRequest).order_by(DataRequest.requested_at.desc()).limit(limit)
        if status is not None:
            stmt = stmt.where(DataRequest.status == status)
        rows = (await uow.session.execute(stmt)).scalars().all()
        result = {
            "items": [
                {
                    "id": str(r.id),
                    "user_id": str(r.user_id),
                    "request_type": r.request_type,
                    "status": r.status,
                    "requested_at": r.requested_at.isoformat(),
                    "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                    "notes": r.notes,
                }
                for r in rows
            ]
        }
    return result


@router.post("/data-requests/{request_id}/update")
async def update_data_request(
    request_id: uuid.UUID,
    body: DataRequestUpdate,
    request: Request,
    principal: DataRequestsManage,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        now: dt.datetime = request.app.state.clock.now()
        row = await session.scalar(
            select(DataRequest).where(DataRequest.id == request_id).with_for_update()
        )
        if row is None:
            raise NotFound()
        before = row.status
        if before != "requested":
            # Concurrent/conflicting starts serialize on the row lock above:
            # exactly one wins requested -> in_progress; a distinct second
            # start (new idempotency key) conflicts instead of duplicating.
            raise Conflict(
                details={
                    "reason": "data_request_not_startable",
                    "current_status": before,
                }
            )
        row.status = body.status
        if body.notes is not None:
            row.notes = body.notes
        audit(
            session,
            actor=principal.actor,
            action="admin.data_request_updated",
            entity="data_request",
            target=request_id,
            now=now,
            before={"status": before},
            after={"status": body.status},
        )
        await session.flush()
        return {
            "id": str(row.id),
            "status": row.status,
            "completed_at": row.completed_at.isoformat() if row.completed_at else None,
            "notes": row.notes,
        }

    return await _mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.data_requests.update", work
    )


# ---------------------------------------------------------------------------
# Payments console reads + reconciliation resolve (reuse, D-18-E)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Consolidated support queue (E-16 Option A)
# ---------------------------------------------------------------------------


@router.get("/support-queue")
async def support_queue(
    request: Request,
    principal: SupportQueueRead,
    kind: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """One merged, permission-filtered support worklist (E-16 Option A).

    Actionable items across safety reports, disputes, data requests,
    honour appeals and risk flags, ordered urgent-safety-first then
    oldest-first. Each kind is visible only when the caller's role holds
    that kind's read permission; ``counts`` reports the actionable total
    per visible kind. The per-queue endpoints remain the drill-down.
    """
    if kind is not None and kind not in _SUPPORT_QUEUE_PERMISSIONS:
        raise ValidationFailed(details={"reason": "unknown_support_queue_kind"})
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        role = await uow.session.scalar(
            select(AdminUser.role).where(AdminUser.id == principal.actor)
        )
        grants = ROLE_PERMISSIONS.get(str(role or ""), frozenset())
        visible = {
            item_kind
            for item_kind, permission in _SUPPORT_QUEUE_PERMISSIONS.items()
            if permission in grants
        }
        if kind is not None:
            visible &= {kind}
        if not visible:
            raise Forbidden()

        items: list[dict[str, Any]] = []
        counts: dict[str, int] = {}

        if "safety_report" in visible:
            counts["safety_report"] = int(
                await uow.session.scalar(
                    select(func.count(UserReport.id)).where(UserReport.status == "open")
                )
                or 0
            )
            rows = (
                (
                    await uow.session.execute(
                        select(UserReport)
                        .where(UserReport.status == "open")
                        .order_by(UserReport.created_at.asc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            for r in rows:
                items.append(
                    {
                        "kind": "safety_report",
                        "id": str(r.id),
                        "status": r.status,
                        "created_at": r.created_at.isoformat(),
                        "urgent": r.urgent,
                        "reporter_user_id": (
                            str(r.reporter_user_id) if USERS_MODERATE in grants else None
                        ),
                        "subject_user_id": str(r.subject_user_id),
                        "category": r.category,
                        "job_id": str(r.job_id) if r.job_id else None,
                        "assignment_id": str(r.assignment_id) if r.assignment_id else None,
                    }
                )

        if "dispute" in visible:
            counts["dispute"] = int(
                await uow.session.scalar(
                    select(func.count(Dispute.id)).where(Dispute.status.in_(_OPEN_DISPUTE_STATUSES))
                )
                or 0
            )
            rows = (
                (
                    await uow.session.execute(
                        select(Dispute)
                        .where(Dispute.status.in_(_OPEN_DISPUTE_STATUSES))
                        .order_by(Dispute.created_at.asc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            for r in rows:
                items.append(
                    {
                        "kind": "dispute",
                        "id": str(r.id),
                        "status": r.status,
                        "created_at": r.created_at.isoformat(),
                        "urgent": False,
                        "dispute_kind": r.kind,
                        "category": r.category,
                        "raised_by": str(r.raised_by),
                        "against_user_id": str(r.against_user_id),
                        "assignment_id": str(r.assignment_id) if r.assignment_id else None,
                    }
                )

        if "data_request" in visible:
            counts["data_request"] = int(
                await uow.session.scalar(
                    select(func.count(DataRequest.id)).where(
                        DataRequest.status.in_(("requested", "in_progress"))
                    )
                )
                or 0
            )
            rows = (
                (
                    await uow.session.execute(
                        select(DataRequest)
                        .where(DataRequest.status.in_(("requested", "in_progress")))
                        .order_by(DataRequest.requested_at.asc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            for r in rows:
                items.append(
                    {
                        "kind": "data_request",
                        "id": str(r.id),
                        "status": r.status,
                        "created_at": r.requested_at.isoformat(),
                        "urgent": False,
                        "user_id": str(r.user_id),
                        "request_type": r.request_type,
                    }
                )

        if "honour_appeal" in visible:
            counts["honour_appeal"] = int(
                await uow.session.scalar(
                    select(func.count(HonourAppeal.id)).where(
                        HonourAppeal.state.in_(("open", "under_review"))
                    )
                )
                or 0
            )
            rows = (
                (
                    await uow.session.execute(
                        select(HonourAppeal)
                        .where(HonourAppeal.state.in_(("open", "under_review")))
                        .order_by(HonourAppeal.created_at.asc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            for r in rows:
                items.append(
                    {
                        "kind": "honour_appeal",
                        "id": str(r.id),
                        "status": r.state,
                        "created_at": r.created_at.isoformat(),
                        "urgent": False,
                        "appellant_id": str(r.appellant_id),
                        "honour_event_id": str(r.honour_event_id),
                    }
                )

        if "risk_flag" in visible:
            counts["risk_flag"] = int(
                await uow.session.scalar(
                    select(func.count(RiskFlag.id)).where(
                        RiskFlag.status.in_(("open", "reviewed", "escalated"))
                    )
                )
                or 0
            )
            rows = (
                (
                    await uow.session.execute(
                        select(RiskFlag)
                        .where(RiskFlag.status.in_(("open", "reviewed", "escalated")))
                        .order_by(RiskFlag.created_at.asc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            for r in rows:
                items.append(
                    {
                        "kind": "risk_flag",
                        "id": str(r.id),
                        "status": r.status,
                        "created_at": r.created_at.isoformat(),
                        "urgent": False,
                        "user_id": str(r.user_id),
                        "flag_type": r.flag_type,
                    }
                )

        items.sort(
            key=lambda item: (
                0 if item["urgent"] else 1,
                item["created_at"],
                item["kind"],
                item["id"],
            )
        )
        result = {"items": items[:limit], "counts": counts, "total": sum(counts.values())}
    return result


@router.get("/payments/tranches")
async def list_tranches(
    request: Request,
    _principal: PaymentsRead,
    status: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    assignment_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        stmt = select(EscrowTranche).order_by(EscrowTranche.created_at.desc()).limit(limit)
        if status is not None:
            stmt = stmt.where(EscrowTranche.status == status)
        if kind is not None:
            stmt = stmt.where(EscrowTranche.kind == kind)
        if assignment_id is not None:
            stmt = stmt.where(EscrowTranche.assignment_id == assignment_id)
        rows = (await uow.session.execute(stmt)).scalars().all()
        result = {
            "items": [
                {
                    "id": str(t.id),
                    "assignment_id": str(t.assignment_id),
                    "kind": t.kind,
                    "status": t.status,
                    "amount_paise": int(t.amount_paise),
                    "released_paise": int(t.released_to_worker_paise),
                    "refunded_paise": int(t.refunded_to_employer_paise),
                }
                for t in rows
            ]
        }
    return result


@router.post("/payments/reconciliation/items/{item_id}/resolve")
async def resolve_reconciliation_item(
    item_id: uuid.UUID,
    body: ReasonBody,
    request: Request,
    principal: PaymentsManageRecent,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        now: dt.datetime = request.app.state.clock.now()
        row = await session.scalar(
            select(ReconciliationItem).where(ReconciliationItem.id == item_id).with_for_update()
        )
        if row is None:
            raise NotFound()
        if row.resolved_at is not None or row.disposition == "resolved":
            raise Conflict(details={"reason": "reconciliation_item_already_resolved"})
        # §12: legacy resolve is the terminal disposition step; it writes
        # the disposition columns (0010) alongside resolved_by/resolved_at
        # so both lifecycles stay consistent.
        row.resolved_by = principal.actor
        row.resolved_at = now
        row.disposition = "resolved"
        row.disposition_by = principal.actor
        row.disposition_at = now
        audit(
            session,
            actor=principal.actor,
            action="payment.reconciliation_resolved",
            entity="reconciliation_item",
            target=item_id,
            now=now,
            reason=body.reason.strip(),
            after={"item_type": row.item_type, "disposition": "resolved"},
        )
        await session.flush()
        return {
            "id": str(row.id),
            "item_type": row.item_type,
            "resolved_by": str(row.resolved_by),
            "resolved_at": row.resolved_at.isoformat(),
            "disposition": row.disposition,
            "disposition_by": str(row.disposition_by),
            "disposition_at": row.disposition_at.isoformat(),
        }

    return await _mutate(
        request,
        principal,
        idempotency_key,
        body.model_dump(),
        "admin.payments.reconciliation_resolve",
        work,
    )


@router.post("/payments/reconciliation/items/{item_id}/disposition")
async def disposition_reconciliation_item(
    item_id: uuid.UUID,
    body: ReconDispositionBody,
    request: Request,
    principal: PaymentsManageRecent,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    """§12/E-12 lifecycle: unset -> acknowledged -> investigated -> resolved.

    ``resolved`` is terminal and also stamps resolved_by/resolved_at, so
    the legacy resolve endpoint and this endpoint observe one lifecycle.
    Out-of-order transitions refuse with the current disposition named.
    """
    target_disposition = body.disposition

    async def work(session: TransactionSession) -> dict[str, Any]:
        now: dt.datetime = request.app.state.clock.now()
        row = await session.scalar(
            select(ReconciliationItem).where(ReconciliationItem.id == item_id).with_for_update()
        )
        if row is None:
            raise NotFound()
        current = row.disposition
        if row.resolved_at is not None or current == "resolved":
            raise Conflict(details={"reason": "reconciliation_item_already_resolved"})
        allowed = {
            "acknowledged": current is None,
            "investigated": current == "acknowledged",
            "resolved": current in ("acknowledged", "investigated"),
        }[target_disposition]
        if not allowed:
            raise Conflict(
                details={
                    "reason": "reconciliation_disposition_conflict",
                    "disposition": current,
                    "requested": target_disposition,
                }
            )
        row.disposition = target_disposition
        row.disposition_by = principal.actor
        row.disposition_at = now
        if target_disposition == "resolved":
            row.resolved_by = principal.actor
            row.resolved_at = now
        audit(
            session,
            actor=principal.actor,
            action="payment.reconciliation_disposition",
            entity="reconciliation_item",
            target=item_id,
            now=now,
            reason=body.reason.strip(),
            before={"disposition": current},
            after={"disposition": target_disposition, "item_type": row.item_type},
        )
        await session.flush()
        return {
            "id": str(row.id),
            "item_type": row.item_type,
            "disposition": row.disposition,
            "disposition_by": str(row.disposition_by),
            "disposition_at": row.disposition_at.isoformat(),
            "resolved_by": str(row.resolved_by) if row.resolved_by else None,
            "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        }

    return await _mutate(
        request,
        principal,
        idempotency_key,
        body.model_dump(),
        "admin.payments.reconciliation_disposition",
        work,
    )


# ---------------------------------------------------------------------------
# Audit log viewer + CSV export (super_admin only)
# ---------------------------------------------------------------------------


def _audit_stmt(
    *,
    actor_id: uuid.UUID | None,
    actor_type: str | None,
    entity_type: str | None,
    entity_id: uuid.UUID | None,
    action: str | None,
    created_from: dt.datetime | None,
    created_to: dt.datetime | None,
) -> Any:
    stmt = select(AuditLog).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    if actor_id is not None:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    if actor_type is not None:
        stmt = stmt.where(AuditLog.actor_type == actor_type)
    if entity_type is not None:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    if entity_id is not None:
        stmt = stmt.where(AuditLog.entity_id == entity_id)
    if action is not None:
        stmt = stmt.where(AuditLog.action == action)
    if created_from is not None:
        stmt = stmt.where(AuditLog.created_at >= created_from)
    if created_to is not None:
        stmt = stmt.where(AuditLog.created_at <= created_to)
    return stmt


@router.get("/audit-log")
async def audit_log(
    request: Request,
    _principal: AuditRead,
    actor_id: uuid.UUID | None = Query(default=None),
    actor_type: str | None = Query(default=None),
    entity_type: str | None = Query(default=None),
    entity_id: uuid.UUID | None = Query(default=None),
    action: str | None = Query(default=None),
    created_from: dt.datetime | None = Query(default=None),
    created_to: dt.datetime | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    stmt = _audit_stmt(
        actor_id=actor_id,
        actor_type=actor_type,
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        created_from=created_from,
        created_to=created_to,
    ).limit(limit)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        rows = (await uow.session.execute(stmt)).scalars().all()
        result = {
            "items": [
                {
                    "id": str(r.id),
                    "created_at": r.created_at.isoformat(),
                    "actor_type": r.actor_type,
                    "actor_id": str(r.actor_id) if r.actor_id else None,
                    "action": r.action,
                    "entity_type": r.entity_type,
                    "entity_id": str(r.entity_id),
                    "reason": r.reason,
                    "request_id": r.request_id,
                    "before": r.before,
                    "after": r.after,
                }
                for r in rows
            ]
        }
    return result


def _csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    # Spreadsheet formula-injection guard for exported free-text fields.
    if text[:1] in {"=", "+", "-", "@", "\t", "\r"}:
        return "'" + text
    return text


@router.get("/audit-log.csv")
async def audit_log_csv(
    request: Request,
    principal: AuditExportRecent,
    actor_id: uuid.UUID | None = Query(default=None),
    actor_type: str | None = Query(default=None),
    entity_type: str | None = Query(default=None),
    entity_id: uuid.UUID | None = Query(default=None),
    action: str | None = Query(default=None),
    created_from: dt.datetime | None = Query(default=None),
    created_to: dt.datetime | None = Query(default=None),
    limit: int = Query(default=1000, ge=1, le=5000),
    reason: str | None = Query(default=None, max_length=500),
) -> Response:
    """§13: bulk audit export is super_admin + recent-TOTP + reasoned and
    audited, size-bounded all-or-nothing (never silently truncated), and
    column-whitelisted (snapshots never leave in CSV form). The reason is
    validated in-handler so authorization denials still resolve first.
    """
    if reason is None or not reason.strip():
        raise ValidationFailed(details={"reason": "audit_export_reason_required"})
    stmt = _audit_stmt(
        actor_id=actor_id,
        actor_type=actor_type,
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        created_from=created_from,
        created_to=created_to,
    ).limit(limit + 1)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        rows = (await uow.session.execute(stmt)).scalars().all()
        if len(rows) > limit:
            raise Conflict(
                details={
                    "reason": "audit_export_exceeds_limit",
                    "limit": limit,
                    "hint": "narrow the filters or raise limit (max 5000)",
                }
            )
        audit(
            uow.session,
            actor=principal.actor,
            action="admin.audit_log_exported",
            entity="audit_log_export",
            target=principal.actor,
            now=request.app.state.clock.now(),
            reason=reason.strip(),
            after={
                "rows": len(rows),
                "limit": limit,
                "actor_id": str(actor_id) if actor_id else None,
                "entity_type": entity_type,
                "action": action,
            },
        )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "id",
            "created_at",
            "actor_type",
            "actor_id",
            "action",
            "entity_type",
            "entity_id",
            "reason",
            "request_id",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                _csv_cell(r.id),
                _csv_cell(r.created_at.isoformat()),
                _csv_cell(r.actor_type),
                _csv_cell(r.actor_id),
                _csv_cell(r.action),
                _csv_cell(r.entity_type),
                _csv_cell(r.entity_id),
                _csv_cell(r.reason),
                _csv_cell(r.request_id),
            ]
        )
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="audit-log.csv"'},
    )


__all__ = ["router"]
