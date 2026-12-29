"""Authenticated user safety HTTP routes: blocks and reports (Prompt 18).

Paths follow the normative Part M6/G9 shape: ``POST/DELETE /me/blocks/{user_id}``
and ``GET /me/blocks`` on the full ``Current`` dependency; reports
(``POST /reports``, ``GET /me/reports``) stay on ``RestrictedCurrent`` so a
suspended phone-verified user can still report (D-18-C/E). Blocking prevents
new discovery/requests through the existing bidirectional predicates; it
never touches existing wage, evidence or support obligations (M5/M6).

E-14 (owner-approved final closure): the report category catalogue is closed
(``unsafe_workplace``, ``harassment``, ``violence``, ``wage_theft``, ``fraud``,
``other``), urgency is derived server-side and persisted, and ordinary
(non-urgent) reports are quota-limited to 10 per account per Asia/Kolkata
calendar day with transactional enforcement. Urgent reports are never
quota-refused. No report ever triggers an automatic Honour, suspension,
financial or employment consequence.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any, Final
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, func, select, text

from app.core.errors import Conflict, NotFound, RateLimited, ValidationFailed
from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.identity import User
from app.db.models.trust_ops import AuditLog, UserBlock, UserReport
from app.modules.auth.router import Current, RestrictedCurrent

router = APIRouter(tags=["safety"])

#: E-14 approved report category catalogue (closed set; server-validated).
REPORT_CATEGORIES: Final[frozenset[str]] = frozenset(
    {"unsafe_workplace", "harassment", "violence", "wage_theft", "fraud", "other"}
)
#: Categories that are urgent regardless of any client indication. The client
#: can never downgrade these; urgency is derived here, never accepted.
ALWAYS_URGENT_CATEGORIES: Final[frozenset[str]] = frozenset({"unsafe_workplace", "violence"})
#: Ordinary (non-urgent) accepted reports per account per Asia/Kolkata day.
ORDINARY_REPORT_DAILY_QUOTA: Final[int] = 10
IST: Final[ZoneInfo] = ZoneInfo("Asia/Kolkata")
Key = Annotated[str | None, Header(alias="Idempotency-Key")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReportCreate(StrictModel):
    subject_user_id: uuid.UUID
    category: str = Field(min_length=1, max_length=64)
    #: Reporter-declared immediate danger. Only ever *raises* urgency (for
    #: ``harassment``); it can never lower a mandatory-urgent category.
    immediate_danger: bool = False
    job_id: uuid.UUID | None = None
    assignment_id: uuid.UUID | None = None
    evidence: dict[str, Any] | list[Any] | None = None
    reason: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _at_most_one_scope(self) -> ReportCreate:
        if self.job_id is not None and self.assignment_id is not None:
            raise ValueError("Provide at most one of job_id or assignment_id.")
        return self


def _user_id(current: Any) -> uuid.UUID:
    user, _session, _roles = current
    return uuid.UUID(str(user.id))


def _serialize_block(row: UserBlock) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "blocker_user_id": str(row.blocker_user_id),
        "subject_user_id": str(row.subject_user_id),
        "blocked_at": row.blocked_at.isoformat(),
        "unblocked_at": row.unblocked_at.isoformat() if row.unblocked_at else None,
    }


def _serialize_report(row: UserReport) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "reporter_user_id": str(row.reporter_user_id),
        "subject_user_id": str(row.subject_user_id),
        "job_id": str(row.job_id) if row.job_id else None,
        "assignment_id": str(row.assignment_id) if row.assignment_id else None,
        "category": row.category,
        "urgent": row.urgent,
        "status": row.status,
        "reason": row.reason,
        "created_at": row.created_at.isoformat(),
    }


@router.post("/me/blocks/{subject_user_id}", status_code=201)
async def create_block(
    subject_user_id: uuid.UUID, request: Request, current: Current
) -> dict[str, Any]:
    blocker_id = _user_id(current)
    if subject_user_id == blocker_id:
        raise ValidationFailed(details={"reason": "cannot_block_self"})
    now = request.app.state.clock.now()
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        subject = await uow.session.scalar(select(User.id).where(User.id == subject_user_id))
        if subject is None:
            raise NotFound()
        existing = await uow.session.scalar(
            select(UserBlock).where(
                and_(
                    UserBlock.blocker_user_id == blocker_id,
                    UserBlock.subject_user_id == subject_user_id,
                    UserBlock.unblocked_at.is_(None),
                )
            )
        )
        if existing is not None:
            # Idempotent re-block: the unique active-pair index guarantees one
            # row; returning it keeps replay honest instead of inventing a new one.
            result = _serialize_block(existing)
        else:
            block = UserBlock(
                blocker_user_id=blocker_id,
                subject_user_id=subject_user_id,
                blocked_at=now,
            )
            uow.session.raw.add(block)
            await uow.session.flush()
            # Prompt 18: a fresh block terminates still-PENDING requests
            # between the pair inside this same transaction, through the
            # existing Prompt 12 machinery (direction-aware withdraw /
            # reject / expire edges, timer retirement, honest outbox
            # notices). Confirmed bookings are never touched, and an
            # unblock can never revive a terminated request.
            from app.modules.requests.service import RequestService

            request_service = RequestService(
                request.app.state.sessionmaker,
                request.app.state.clock,
                request.app.state.settings_service,
                deployment_payment_mode=request.app.state.settings.payment_mode.value,
                mock_allowed=request.app.state.settings.app_env.value != "prod",
            )
            await request_service.terminate_pending_between(
                uow.session,
                blocker_id=blocker_id,
                subject_id=subject_user_id,
                now=now,
            )
            result = _serialize_block(block)
    return result


@router.delete("/me/blocks/{subject_user_id}")
async def remove_block(
    subject_user_id: uuid.UUID, request: Request, current: Current
) -> dict[str, Any]:
    blocker_id = _user_id(current)
    now = request.app.state.clock.now()
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        block = await uow.session.scalar(
            select(UserBlock)
            .where(
                and_(
                    UserBlock.blocker_user_id == blocker_id,
                    UserBlock.subject_user_id == subject_user_id,
                    UserBlock.unblocked_at.is_(None),
                )
            )
            .with_for_update()
        )
        if block is None:
            raise NotFound()
        # DB created_at is server-stamped; never let app-clock skew violate
        # the unblocked_at >= created_at check constraint.
        block.unblocked_at = max(now, block.created_at)
        await uow.session.flush()
        result = _serialize_block(block)
    return result


@router.get("/me/blocks")
async def list_my_blocks(request: Request, current: Current) -> dict[str, Any]:
    blocker_id = _user_id(current)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(UserBlock)
                    .where(
                        and_(
                            UserBlock.blocker_user_id == blocker_id,
                            UserBlock.unblocked_at.is_(None),
                        )
                    )
                    .order_by(UserBlock.blocked_at.desc())
                    .limit(200)
                )
            )
            .scalars()
            .all()
        )
        result = {"items": [_serialize_block(r) for r in rows]}
    return result


def _ist_day_bounds(now: dt.datetime) -> tuple[dt.datetime, dt.datetime, dt.date]:
    """Asia/Kolkata calendar-day bounds (E-14 quota day) containing ``now``."""
    day = now.astimezone(IST).date()
    start = dt.datetime.combine(day, dt.time.min, tzinfo=IST)
    return start, start + dt.timedelta(days=1), day


async def _enforce_ordinary_quota(
    session: TransactionSession, *, reporter_id: uuid.UUID, now: dt.datetime
) -> None:
    """Durable per-account ordinary-report quota (E-14), transactional.

    Serialized per account with a transaction-scoped advisory lock, then
    counted inside the same transaction as the insert it guards: concurrent
    submissions across instances cannot exceed the quota, an idempotent
    replay never reaches this function (the stored response is returned),
    and a rolled-back submission consumes nothing because the count and the
    insert commit or abort together.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
        {"lock_key": f"safety-report-quota:{reporter_id}"},
    )
    start, end, day = _ist_day_bounds(now)
    accepted = await session.scalar(
        select(func.count(UserReport.id)).where(
            UserReport.reporter_user_id == reporter_id,
            UserReport.urgent.is_(False),
            UserReport.created_at >= start,
            UserReport.created_at < end,
        )
    )
    if int(accepted or 0) >= ORDINARY_REPORT_DAILY_QUOTA:
        retry_after = max(1, int((end - now).total_seconds()))
        raise RateLimited(
            retry_after=retry_after,
            details={
                "reason": "ordinary_report_daily_quota_exhausted",
                "limit": ORDINARY_REPORT_DAILY_QUOTA,
                "day": day.isoformat(),
                "scope": "account",
            },
        )


@router.post("/reports", status_code=201)
async def create_report(
    body: ReportCreate,
    request: Request,
    current: RestrictedCurrent,
    idempotency_key: Key = None,
) -> JSONResponse:
    reporter_id = _user_id(current)
    if body.subject_user_id == reporter_id:
        raise Conflict(details={"reason": "cannot_report_self"})
    category = body.category.strip().lower()
    if category not in REPORT_CATEGORIES:
        raise ValidationFailed(details={"reason": "unknown_safety_category"})
    # Urgency is derived server-side (E-14): mandatory categories can never
    # be downgraded by the client, and harassment escalates only on an
    # explicit immediate-danger indication.
    urgent = category in ALWAYS_URGENT_CATEGORIES or (
        category == "harassment" and body.immediate_danger
    )
    now = request.app.state.clock.now()
    route = "safety.reports.create"
    context = IdempotencyContext(
        key=validate_key(idempotency_key),
        scope=reporter_id,
        route=route,
        request_hash=request_fingerprint(
            scope=reporter_id,
            method=request.method,
            route=route,
            path_params=request.path_params,
            body=body.model_dump(),
        ),
    )

    async def work(session: TransactionSession) -> dict[str, Any]:
        subject = await session.scalar(select(User.id).where(User.id == body.subject_user_id))
        if subject is None:
            raise NotFound()
        if not urgent:
            await _enforce_ordinary_quota(session, reporter_id=reporter_id, now=now)
        report = UserReport(
            reporter_user_id=reporter_id,
            subject_user_id=body.subject_user_id,
            job_id=body.job_id,
            assignment_id=body.assignment_id,
            category=category,
            urgent=urgent,
            evidence=body.evidence,
            status="open",
            reason=body.reason,
            created_at=now,
        )
        session.raw.add(report)
        await session.flush()
        if urgent:
            # M6/E-14: an urgent report routes to support immediately — an
            # auditable alert in the same transaction, never an emergency
            # claim and never a silent discard.
            session.raw.add(
                AuditLog(
                    actor_type="user",
                    actor_id=reporter_id,
                    action="user_report.urgent",
                    entity_type="user",
                    entity_id=body.subject_user_id,
                    reason=f"user_report:{report.id}",
                    after={"report_id": str(report.id), "category": category, "urgent": True},
                    created_at=now,
                )
            )
        return _serialize_report(report)

    async def operation(session: Any) -> EndpointResult:
        return EndpointResult(status_code=201, body=await work(TransactionSession(session)))

    result = await context.execute(
        store=request.app.state.idempotency_store,
        sessionmaker=request.app.state.sessionmaker,
        work=operation,
        settings=request.app.state.settings,
        clock=request.app.state.clock,
    )
    return JSONResponse(content=result.body, status_code=result.status_code)


@router.get("/me/reports")
async def list_my_reports(request: Request, current: RestrictedCurrent) -> dict[str, Any]:
    reporter_id = _user_id(current)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(UserReport)
                    .where(UserReport.reporter_user_id == reporter_id)
                    .order_by(UserReport.created_at.desc())
                    .limit(200)
                )
            )
            .scalars()
            .all()
        )
        result = {"items": [_serialize_report(r) for r in rows]}
    return result


__all__ = ["router"]
