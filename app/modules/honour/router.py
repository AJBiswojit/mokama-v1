"""Honour Score HTTP boundary: owner history, appeals and authorised review.

Routes under ``/api/v1``. Mutating routes run inside the existing HTTP
idempotency contract; the durable Honour event identity is separate and outlives
any idempotency key expiry. No route can set an arbitrary profile score.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.errors import NotFound
from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.pagination import CursorCodec
from app.core.uow import TransactionSession, UnitOfWork
from app.modules.admin_auth.permissions import REVIEW
from app.modules.admin_auth.router import authorized
from app.modules.admin_auth.service import Principal as AdminPrincipal
from app.modules.auth.router import Current
from app.modules.honour import repository as repo
from app.modules.honour import service as honour_service
from app.modules.honour.events import OPERATION_REF_PATTERN, STATEMENT_MAX_LENGTH

router = APIRouter(tags=["honour"])


def _codec(request: Request) -> CursorCodec:
    settings = request.app.state.settings
    return CursorCodec(
        settings.app_secret.get_secret_value(),
        ttl_seconds=settings.pagination_cursor_ttl_seconds,
    )


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AppealCreate(StrictBody):
    statement: str | None = Field(default=None, min_length=1, max_length=STATEMENT_MAX_LENGTH)


class AppealDecision(StrictBody):
    decision: Literal["approve", "reject"]
    reason: str = Field(min_length=3, max_length=500, pattern=r"\S")


class AdjustBody(StrictBody):
    user_id: uuid.UUID
    role: Literal["worker", "employer"]
    delta: int = Field(ge=-10, le=10)
    reason: str = Field(min_length=3, max_length=500, pattern=r"\S")
    operation_ref: str = Field(pattern=OPERATION_REF_PATTERN)


Key = Annotated[str | None, Header(alias="Idempotency-Key")]
ReviewAdmin = Annotated[AdminPrincipal, Depends(authorized(REVIEW))]
AdjustAdmin = Annotated[AdminPrincipal, Depends(authorized(REVIEW, recent=True))]


def _jsonable(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


async def _mutate(
    request: Request,
    *,
    scope: uuid.UUID,
    key: Key,
    body: Any,
    route: str,
    status_code: int,
    work: Any,
) -> JSONResponse:
    context = IdempotencyContext(
        key=validate_key(key),
        scope=scope,
        route=route,
        request_hash=request_fingerprint(
            scope=scope,
            method=request.method,
            route=route,
            path_params=request.path_params,
            body=body,
        ),
    )

    async def operation(session: Any) -> EndpointResult:
        return EndpointResult(
            status_code=status_code, body=_jsonable(await work(TransactionSession(session)))
        )

    result = await context.execute(
        store=request.app.state.idempotency_store,
        sessionmaker=request.app.state.sessionmaker,
        work=operation,
        settings=request.app.state.settings,
        clock=request.app.state.clock,
    )
    return JSONResponse(content=result.body, status_code=result.status_code)


@router.get("/me/honour")
async def my_honour(
    request: Request,
    user: Current,
    role: Literal["worker", "employer"] | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
) -> JSONResponse:
    """Owner score, label, counters and event history with reasons."""
    now = request.app.state.clock.now()
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        body = await honour_service.history(
            uow.session,
            user_id=user[0].id,
            role=role,
            cursor_token=cursor,
            limit=limit,
            codec=_codec(request),
            now=now,
        )
    return JSONResponse(content=_jsonable(body), headers={"Cache-Control": "no-store"})


@router.post("/me/honour/events/{event_id}/appeals", status_code=201)
async def create_appeal(
    event_id: uuid.UUID,
    body: AppealCreate,
    request: Request,
    user: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    payload = {"statement": body.statement}
    now = request.app.state.clock.now()

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await honour_service.submit_appeal(
            session,
            user_id=user[0].id,
            event_id=event_id,
            statement=body.statement,
            now=now,
            settings=request.app.state.settings_service,
        )

    return await _mutate(
        request,
        scope=user[0].id,
        key=idempotency_key,
        body=payload,
        route="me.honour.appeals",
        status_code=201,
        work=work,
    )


@router.get("/admin/honour/appeals")
async def admin_appeals(
    request: Request,
    principal: ReviewAdmin,
    state: Literal["open", "under_review", "approved", "rejected", "closed"] | None = Query(
        default=None
    ),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
) -> JSONResponse:
    now = request.app.state.clock.now()
    filters = {"purpose": "admin_honour_appeals", "state": state or "*"}
    before = None
    codec = _codec(request)
    if cursor:
        decoded = codec.decode(cursor, filters=filters, now=now, caller=str(principal.actor))
        before = (decoded.created_at, decoded.row_id)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        rows = await repo.appeals_page(uow.session, state=state, before=before, limit=limit + 1)
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = codec.encode(
            created_at=last.created_at,
            row_id=last.id,
            filters=filters,
            now=now,
            caller=str(principal.actor),
        )
    return JSONResponse(
        content=_jsonable(
            {
                "items": [
                    {
                        "id": str(row.id),
                        "honour_event_id": str(row.honour_event_id),
                        "appellant_id": str(row.appellant_id),
                        "state": row.state,
                        "reason": row.reason,
                        "reviewer_id": str(row.reviewer_id) if row.reviewer_id else None,
                        "created_at": row.created_at,
                        "decision_at": row.decision_at,
                    }
                    for row in page
                ],
                "next_cursor": next_cursor,
                "has_more": has_more,
            }
        )
    )


@router.get("/admin/honour/appeals/{appeal_id}")
async def admin_appeal_detail(
    appeal_id: uuid.UUID, request: Request, principal: ReviewAdmin
) -> JSONResponse:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        appeal = await repo.appeal_by_id(uow.session, appeal_id)
        event = (
            await repo.event_by_id(uow.session, appeal.honour_event_id)
            if appeal is not None
            else None
        )
    if appeal is None:
        raise NotFound()
    statement = None
    if isinstance(appeal.evidence, dict):
        value = appeal.evidence.get("statement")
        if isinstance(value, str):
            statement = value
    return JSONResponse(
        content=_jsonable(
            {
                "id": str(appeal.id),
                "honour_event_id": str(appeal.honour_event_id),
                "appellant_id": str(appeal.appellant_id),
                "state": appeal.state,
                "reason": appeal.reason,
                "reviewer_id": str(appeal.reviewer_id) if appeal.reviewer_id else None,
                "created_at": appeal.created_at,
                "decision_at": appeal.decision_at,
                "evidence": {"statement": statement},
                "event": (
                    {
                        "id": str(event.id),
                        "event_type": event.event_type,
                        "role": event.role,
                        "requested_delta": int(event.delta),
                        "effective_delta": int(event.effective_delta),
                        "score_before": int(event.score_before),
                        "score_after": int(event.score_after),
                        "reason": event.reason,
                    }
                    if event is not None
                    else None
                ),
            }
        )
    )


@router.post("/admin/honour/appeals/{appeal_id}/decide")
async def decide_appeal(
    appeal_id: uuid.UUID,
    body: AppealDecision,
    request: Request,
    principal: ReviewAdmin,
    idempotency_key: Key = None,
) -> JSONResponse:
    now = request.app.state.clock.now()
    settings = request.app.state.settings_service
    actor = honour_service.AdminActor(actor_id=principal.actor, session_id=principal.session)

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await honour_service.decide_appeal(
            session,
            admin=actor,
            appeal_id=appeal_id,
            decision=body.decision,
            reason=body.reason,
            now=now,
            settings=settings,
        )

    return await _mutate(
        request,
        scope=principal.actor,
        key=idempotency_key,
        body=body.model_dump(),
        route="admin.honour.appeals.decide",
        status_code=200,
        work=work,
    )


@router.post("/admin/honour/adjust", status_code=201)
async def admin_adjust(
    body: AdjustBody,
    request: Request,
    principal: AdjustAdmin,
    idempotency_key: Key = None,
) -> JSONResponse:
    now = request.app.state.clock.now()
    settings = request.app.state.settings_service
    actor = honour_service.AdminActor(actor_id=principal.actor, session_id=principal.session)

    async def work(session: TransactionSession) -> dict[str, Any]:
        applied = await honour_service.admin_adjust(
            session,
            admin=actor,
            user_id=body.user_id,
            role=body.role,
            delta=body.delta,
            reason=body.reason,
            operation_ref=body.operation_ref,
            now=now,
            settings=settings,
        )
        return {
            "id": str(applied.id),
            "event_type": applied.event_type,
            "requested_delta": applied.requested_delta,
            "effective_delta": applied.effective_delta,
            "score_before": applied.score_before,
            "score_after": applied.score_after,
            "sequence_no": applied.sequence_no,
            "duplicate": applied.duplicate,
        }

    return await _mutate(
        request,
        scope=principal.actor,
        key=idempotency_key,
        body=body.model_dump(mode="json"),
        route="admin.honour.adjust",
        status_code=201,
        work=work,
    )
