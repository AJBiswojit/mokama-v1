"""Job-management HTTP boundary (Prompt 10, Part G4).

Exactly five routes, all under ``/api/v1``:

===================================  =====  ======  ==================================
Route                                Auth   Role    Purpose
===================================  =====  ======  ==================================
``POST /jobs``                       U      E       Publish a job (``OPEN``)
``GET /jobs/{id}``                   U      any     Role-masked job detail
``PATCH /jobs/{id}``                 U      E       Edit an ``OPEN``, unrequested job
``POST /jobs/{id}/cancel``           U      E/W     Cancel an uncommitted ``OPEN`` job
``GET /me/jobs``                     U      any     The caller's own jobs
===================================  =====  ======  ==================================

Routers contain no business logic: they validate shape, resolve the principal and
hand one caller-owned ``TransactionSession`` to :mod:`app.modules.jobs.service`.
Mutations run inside the existing Prompt 01 HTTP idempotency context, which owns
the transaction and commits the business effect and the replay record together.
The generated job code is therefore part of the replayable response, so a
retried ``POST /jobs`` returns the *same* job rather than a second one — the
durable creation identity for this window. Beyond the idempotency TTL the
guarantee ends; that boundary is documented rather than overstated.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.pagination import SORT_CREATED_DESC, CursorCodec
from app.core.uow import TransactionSession, UnitOfWork
from app.modules.auth.router import Current
from app.modules.jobs import masking
from app.modules.jobs.schemas import JobCancel, JobCreate, JobPatch, ReasonCode
from app.modules.jobs.service import JobService, Principal

router = APIRouter(tags=["jobs"])

Key = Annotated[str | None, Header(alias="Idempotency-Key")]

#: Status filter values the binding listing contract exposes.
LISTABLE_STATUSES: frozenset[str] = frozenset(
    {
        "OPEN",
        "REQUEST_PENDING",
        "ACCEPTED_AWAITING_FUNDING",
        "BOOKED",
        "IN_PROGRESS",
        "COMPLETED",
        "CANCELLED",
        "EXPIRED",
        "DISPUTED",
    }
)


def service(request: Request) -> JobService:
    return JobService(
        request.app.state.sessionmaker,
        request.app.state.clock,
        request.app.state.settings_service,
    )


Svc = Annotated[JobService, Depends(service)]


def _codec(request: Request) -> CursorCodec:
    settings = request.app.state.settings
    return CursorCodec(
        settings.app_secret.get_secret_value(),
        ttl_seconds=settings.pagination_cursor_ttl_seconds,
    )


def _principal(current: Any) -> Principal:
    user, session_row, _roles = current
    return Principal(user_id=user.id, session_id=session_row.id)


def _roles(current: Any) -> set[str]:
    return {role.role for role in current[2]}


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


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
            body=_jsonable(await work(TransactionSession(session))),
        )

    result = await context.execute(
        store=request.app.state.idempotency_store,
        sessionmaker=request.app.state.sessionmaker,
        work=operation,
        settings=request.app.state.settings,
        clock=request.app.state.clock,
    )
    response = JSONResponse(content=result.body, status_code=result.status_code)
    _no_store(response)
    return response


def _jsonable(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@router.post("/jobs", status_code=201)
async def create_job(
    body: JobCreate,
    request: Request,
    current: Current,
    svc: Svc,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Publish a job. Requires an active, approved, adult, consented employer."""
    principal = _principal(current)

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await svc.create(session, principal=principal, body=body)

    return await _mutate(
        request,
        scope=principal.user_id,
        key=idempotency_key,
        body=body.model_dump(mode="json"),
        route="jobs.create",
        status_code=201,
        work=work,
    )


# ---------------------------------------------------------------------------
# Listing (declared before the dynamic detail route)
# ---------------------------------------------------------------------------


@router.get("/me/jobs")
async def my_jobs(
    request: Request,
    current: Current,
    svc: Svc,
    status: Literal[
        "OPEN",
        "REQUEST_PENDING",
        "ACCEPTED_AWAITING_FUNDING",
        "BOOKED",
        "IN_PROGRESS",
        "COMPLETED",
        "CANCELLED",
        "EXPIRED",
        "DISPUTED",
    ]
    | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> JSONResponse:
    """The caller's own job postings, newest first, keyset-paginated."""
    principal = _principal(current)
    roles = _roles(current)
    filters = {"purpose": "me_jobs", "status": status or "*"}
    now = request.app.state.clock.now()
    codec = _codec(request)
    before: tuple[dt.datetime, uuid.UUID] | None = None
    if cursor:
        decoded = codec.decode(cursor, filters=filters, now=now, caller=str(principal.user_id))
        before = (decoded.created_at, decoded.row_id)
    statuses = (status,) if status else None
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        if "employer" not in roles:
            # A worker-only account has no employer postings. An empty owner page
            # is truthful and does not reveal whether any job exists.
            rows: list[Any] = []
        else:
            rows = await svc.listing(
                uow.session, principal=principal, statuses=statuses, before=before, limit=limit + 1
            )
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = codec.encode(
            created_at=last.created_at,
            row_id=last.id,
            sort=SORT_CREATED_DESC,
            filters=filters,
            now=now,
            caller=str(principal.user_id),
        )
    body = {
        "items": [masking.project(row, audience=masking.Audience.OWNER, now=now) for row in page],
        "next_cursor": next_cursor,
        "has_more": has_more,
        "limit": limit,
    }
    response = JSONResponse(content=_jsonable(body))
    _no_store(response)
    return response


# ---------------------------------------------------------------------------
# Detail
# ---------------------------------------------------------------------------


@router.get("/jobs/{job_id}")
async def job_detail(
    job_id: uuid.UUID, request: Request, current: Current, svc: Svc
) -> JSONResponse:
    """Role-aware detail. Unavailable and unauthorized are the same ``404``."""
    principal = _principal(current)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        body = await svc.detail(uow.session, principal=principal, job_id=job_id)
    response = JSONResponse(content=_jsonable(body))
    _no_store(response)
    return response


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


@router.patch("/jobs/{job_id}")
async def edit_job(
    job_id: uuid.UUID,
    body: JobPatch,
    request: Request,
    current: Current,
    svc: Svc,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Edit an ``OPEN`` job that no worker has been asked about yet."""
    principal = _principal(current)

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await svc.edit(session, principal=principal, job_id=job_id, body=body)

    return await _mutate(
        request,
        scope=principal.user_id,
        key=idempotency_key,
        body=body.model_dump(mode="json", exclude_unset=True),
        route="jobs.edit",
        status_code=200,
        work=work,
    )


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(
    job_id: uuid.UUID,
    request: Request,
    current: Current,
    svc: Svc,
    body: JobCancel | None = None,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Cancel an uncommitted ``OPEN`` job.

    A worker-role caller is refused with a documented "not supported yet"
    conflict rather than being treated as the employer: worker cancellation
    requires the authoritative assignment owned by Prompts 12/14.
    """
    principal = _principal(current)
    roles = _roles(current)
    payload = body or JobCancel(reason_code=ReasonCode.OTHER)
    actor_is_worker = "worker" in roles and "employer" not in roles

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await svc.cancel(
            session,
            principal=principal,
            job_id=job_id,
            body=payload,
            actor_is_worker=actor_is_worker,
        )

    return await _mutate(
        request,
        scope=principal.user_id,
        key=idempotency_key,
        body=payload.model_dump(mode="json"),
        route="jobs.cancel",
        status_code=200,
        work=work,
    )


__all__ = ["LISTABLE_STATUSES", "router"]
