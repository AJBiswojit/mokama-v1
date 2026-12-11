"""Discovery HTTP boundary (Prompt 11, Part G4): the five user-facing routes.

===================================  =====  ======  ==========================================
Route                                Auth   Role    Purpose
===================================  =====  ======  ==========================================
``GET /workers/search``              U      E       Candidate search (no score breakdown)
``GET /jobs/feed``                   U      W       District-restricted worker feed
``POST /jobs/{id}/interest``         U      W       Express (or idempotently re-assert) interest
``DELETE /jobs/{id}/interest``       U      W       Withdraw interest (always available)
``GET /jobs/{id}/interests``         U      E       The owner's interest list
===================================  =====  ======  ==========================================

The admin score-breakdown mirror lives under ``/admin/workers/search`` in the
admin console router (reviewer authority). Routers contain no business logic:
they validate shape, resolve the principal and hand one caller-owned
``TransactionSession`` to :mod:`app.modules.discovery.service`. Mutations run
inside the existing Prompt 01 HTTP idempotency context. This router is
registered *before* the jobs router so ``GET /jobs/feed`` is not shadowed by
``GET /jobs/{job_id}``.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.pagination import (
    SORT_CREATED_PROXIMITY_DESC,
    SORT_SCORE_UPDATED_DESC,
    CursorCodec,
)
from app.core.uow import TransactionSession, UnitOfWork
from app.modules.auth.router import Current
from app.modules.discovery.service import (
    DiscoveryService,
    feed_filters,
    interests_filters,
    search_filters,
)

router = APIRouter(tags=["discovery"])

Key = Annotated[str | None, Header(alias="Idempotency-Key")]


def service(request: Request) -> DiscoveryService:
    return DiscoveryService(
        request.app.state.sessionmaker,
        request.app.state.clock,
        request.app.state.settings_service,
    )


Svc = Annotated[DiscoveryService, Depends(service)]


def codec_for(request: Request) -> CursorCodec:
    settings = request.app.state.settings
    return CursorCodec(
        settings.app_secret.get_secret_value(),
        ttl_seconds=settings.pagination_cursor_ttl_seconds,
    )


def principal_user_id(current: Any) -> uuid.UUID:
    user, _session_row, _roles = current
    return uuid.UUID(str(user.id))


def jsonable(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    return value


def no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


async def mutate(
    request: Request,
    *,
    scope: uuid.UUID,
    key: Key,
    body: Any,
    route: str,
    status_code: int,
    work: Any,
) -> JSONResponse:
    """Run one idempotent mutation inside the shared HTTP contract."""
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
            status_code=status_code,
            body=jsonable(await work(TransactionSession(session))),
        )

    result = await context.execute(
        store=request.app.state.idempotency_store,
        sessionmaker=request.app.state.sessionmaker,
        work=operation,
        settings=request.app.state.settings,
        clock=request.app.state.clock,
    )
    response = JSONResponse(content=result.body, status_code=result.status_code)
    no_store(response)
    return response


# ---------------------------------------------------------------------------
# Candidate search (employer)
# ---------------------------------------------------------------------------


@router.get("/workers/search")
async def worker_search(
    request: Request,
    current: Current,
    svc: Svc,
    job_id: uuid.UUID | None = Query(default=None),
    trade_id: uuid.UUID | None = Query(default=None),
    district_id: uuid.UUID | None = Query(default=None),
    block_id: uuid.UUID | None = Query(default=None),
    pincode: str | None = Query(default=None, min_length=6, max_length=6),
    min_honour: int | None = Query(default=None, ge=0, le=100),
    available_only: bool = Query(default=False),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> JSONResponse:
    """Scored candidate search. Never exposes the score breakdown."""
    user_id = principal_user_id(current)
    now = request.app.state.clock.now()
    codec = codec_for(request)
    filters = search_filters(
        admin=False,
        job_id=job_id,
        trade_id=trade_id,
        district_id=district_id,
        block_id=block_id,
        pincode=pincode,
        min_honour=min_honour,
        available_only=available_only,
    )
    cursor_keys: tuple[float, dt.datetime, uuid.UUID] | None = None
    if cursor:
        decoded = codec.decode(
            cursor,
            sort=SORT_SCORE_UPDATED_DESC,
            filters=filters,
            now=now,
            caller=str(user_id),
        )
        if decoded.numeric is None:
            from app.core.errors import BadRequest

            raise BadRequest(details={"reason": "cursor_sort_mismatch"})
        cursor_keys = (decoded.numeric, decoded.created_at, decoded.row_id)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        page = await svc.search(
            uow.session,
            actor_user_id=user_id,
            job_id=job_id,
            trade_id=trade_id,
            district_id=district_id,
            block_id=block_id,
            pincode=pincode,
            min_honour=min_honour,
            available_only=available_only,
            admin=False,
            cursor_keys=cursor_keys,
            limit=limit,
            now=now,
        )
    items = page["items"]
    next_cursor = None
    if page["has_more"] and items:
        score, stamp, row_id = items[-1][1]
        next_cursor = codec.encode(
            created_at=stamp,
            row_id=row_id,
            sort=SORT_SCORE_UPDATED_DESC,
            filters=filters,
            now=now,
            caller=str(user_id),
            numeric=score,
        )
    response = JSONResponse(
        content={
            "items": [jsonable(item) for item, _keys in items],
            "next_cursor": next_cursor,
            "has_more": page["has_more"],
            "limit": limit,
        }
    )
    no_store(response)
    return response


# ---------------------------------------------------------------------------
# Worker feed
# ---------------------------------------------------------------------------


@router.get("/jobs/feed")
async def jobs_feed(
    request: Request,
    current: Current,
    svc: Svc,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> JSONResponse:
    """Eligible jobs for the worker's district (recency, then proximity)."""
    user_id = principal_user_id(current)
    now = request.app.state.clock.now()
    codec = codec_for(request)
    filters = feed_filters(user_id)
    cursor_keys: tuple[dt.datetime, float, uuid.UUID] | None = None
    if cursor:
        decoded = codec.decode(
            cursor,
            sort=SORT_CREATED_PROXIMITY_DESC,
            filters=filters,
            now=now,
            caller=str(user_id),
        )
        if decoded.numeric is None:
            from app.core.errors import BadRequest

            raise BadRequest(details={"reason": "cursor_sort_mismatch"})
        cursor_keys = (decoded.created_at, decoded.numeric, decoded.row_id)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        page = await svc.feed(
            uow.session,
            worker_user_id=user_id,
            cursor_keys=cursor_keys,
            limit=limit,
            now=now,
        )
    items = page["items"]
    next_cursor = None
    if page["has_more"] and items:
        stamp, proximity, row_id = items[-1][1]
        next_cursor = codec.encode(
            created_at=stamp,
            row_id=row_id,
            sort=SORT_CREATED_PROXIMITY_DESC,
            filters=filters,
            now=now,
            caller=str(user_id),
            numeric=proximity,
        )
    response = JSONResponse(
        content={
            "items": [jsonable(item) for item, _keys in items],
            "next_cursor": next_cursor,
            "has_more": page["has_more"],
            "limit": limit,
        }
    )
    no_store(response)
    return response


# ---------------------------------------------------------------------------
# Interest (worker)
# ---------------------------------------------------------------------------


@router.post("/jobs/{job_id}/interest", status_code=200)
async def express_interest(
    job_id: uuid.UUID,
    request: Request,
    current: Current,
    svc: Svc,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Express interest in one eligible job (quota-consuming activation)."""
    user_id = principal_user_id(current)

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await svc.express_interest(
            session,
            worker_user_id=user_id,
            job_id=job_id,
            now=request.app.state.clock.now(),
        )

    return await mutate(
        request,
        scope=user_id,
        key=idempotency_key,
        body={"job_id": str(job_id)},
        route="discovery.interest.express",
        status_code=200,
        work=work,
    )


@router.delete("/jobs/{job_id}/interest", status_code=200)
async def withdraw_interest(
    job_id: uuid.UUID,
    request: Request,
    current: Current,
    svc: Svc,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Withdraw interest. Always available — even when browsing is disabled."""
    user_id = principal_user_id(current)

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await svc.withdraw_interest(
            session,
            worker_user_id=user_id,
            job_id=job_id,
            now=request.app.state.clock.now(),
        )

    return await mutate(
        request,
        scope=user_id,
        key=idempotency_key,
        body={"job_id": str(job_id)},
        route="discovery.interest.withdraw",
        status_code=200,
        work=work,
    )


# ---------------------------------------------------------------------------
# Interest listing (employer owner)
# ---------------------------------------------------------------------------


@router.get("/jobs/{job_id}/interests")
async def job_interests(
    job_id: uuid.UUID,
    request: Request,
    current: Current,
    svc: Svc,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> JSONResponse:
    """The owner's scored interest list for one job."""
    user_id = principal_user_id(current)
    now = request.app.state.clock.now()
    codec = codec_for(request)
    filters = interests_filters(job_id)
    cursor_keys: tuple[float, dt.datetime, uuid.UUID] | None = None
    if cursor:
        decoded = codec.decode(
            cursor,
            sort=SORT_SCORE_UPDATED_DESC,
            filters=filters,
            now=now,
            caller=str(user_id),
        )
        if decoded.numeric is None:
            from app.core.errors import BadRequest

            raise BadRequest(details={"reason": "cursor_sort_mismatch"})
        cursor_keys = (decoded.numeric, decoded.created_at, decoded.row_id)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        page = await svc.job_interests(
            uow.session,
            actor_user_id=user_id,
            job_id=job_id,
            cursor_keys=cursor_keys,
            limit=limit,
            now=now,
        )
    items = page["items"]
    next_cursor = None
    if page["has_more"] and items:
        score, stamp, row_id = items[-1][1]
        next_cursor = codec.encode(
            created_at=stamp,
            row_id=row_id,
            sort=SORT_SCORE_UPDATED_DESC,
            filters=filters,
            now=now,
            caller=str(user_id),
            numeric=score,
        )
    response = JSONResponse(
        content={
            "items": [jsonable(item) for item, _keys in items],
            "next_cursor": next_cursor,
            "has_more": page["has_more"],
            "limit": limit,
        }
    )
    no_store(response)
    return response
