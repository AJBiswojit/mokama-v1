"""Authenticated user safety HTTP routes: blocks and reports (Prompt 18).

Paths follow the normative Part M6/G9 shape: ``POST/DELETE /me/blocks/{user_id}``
and ``GET /me/blocks`` on the full ``Current`` dependency; reports
(``POST /reports``, ``GET /me/reports``) stay on ``RestrictedCurrent`` so a
suspended phone-verified user can still report (D-18-C/E). Blocking prevents
new discovery/requests through the existing bidirectional predicates; it
never touches existing wage, evidence or support obligations (M5/M6).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, select

from app.core.errors import Conflict, NotFound, ValidationFailed
from app.core.uow import UnitOfWork
from app.db.models.identity import User
from app.db.models.trust_ops import AuditLog, UserBlock, UserReport
from app.modules.auth.router import Current, RestrictedCurrent

router = APIRouter(tags=["safety"])

#: Categories routed to support immediately (M6 urgent unsafe workplace).
URGENT_CATEGORIES = frozenset({"unsafe_workplace", "safety_urgent"})


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReportCreate(StrictModel):
    subject_user_id: uuid.UUID
    category: str = Field(min_length=1, max_length=64)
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


@router.post("/reports", status_code=201)
async def create_report(
    body: ReportCreate, request: Request, current: RestrictedCurrent
) -> dict[str, Any]:
    reporter_id = _user_id(current)
    if body.subject_user_id == reporter_id:
        raise Conflict(details={"reason": "cannot_report_self"})
    category = body.category.strip()
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        subject = await uow.session.scalar(select(User.id).where(User.id == body.subject_user_id))
        if subject is None:
            raise NotFound()
        report = UserReport(
            reporter_user_id=reporter_id,
            subject_user_id=body.subject_user_id,
            job_id=body.job_id,
            assignment_id=body.assignment_id,
            category=category,
            evidence=body.evidence,
            status="open",
            reason=body.reason,
        )
        uow.session.raw.add(report)
        await uow.session.flush()
        if category.lower() in URGENT_CATEGORIES:
            # M6: an urgent unsafe-workplace report routes to support
            # immediately — an auditable alert, never an emergency claim.
            uow.session.raw.add(
                AuditLog(
                    actor_type="user",
                    actor_id=reporter_id,
                    action="user_report.urgent",
                    entity_type="user",
                    entity_id=body.subject_user_id,
                    reason=f"user_report:{report.id}",
                    after={"report_id": str(report.id), "category": category},
                    created_at=request.app.state.clock.now(),
                )
            )
        result = _serialize_report(report)
    return result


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
