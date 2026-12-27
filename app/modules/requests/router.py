"""Request and booking HTTP boundary (Prompt 12, Part G4).

Exactly five routes, all under ``/api/v1``:

=============================================  =====  ======  ==================================
Route                                          Auth   Role    Purpose
=============================================  =====  ======  ==================================
``POST /jobs/{id}/requests``                   U      E       Offer one worker the listing
``POST /jobs/{id}/requests/{rid}/withdraw``    U      E       Withdraw a pending offer
``POST /requests/{id}/accept``                 U      W       Accept a live offer
``POST /requests/{id}/reject``                 U      W       Decline a live offer
``GET /me/requests``                           U      E/W     The caller's own requests
=============================================  =====  ======  ==================================

There is deliberately no route that mutates an arbitrary state, confirms a
booking, or executes a scheduled action: funding, work execution and disputes
belong to Prompts 13-17. Routers contain no business logic — they validate
shape, resolve the principal and hand one caller-owned ``TransactionSession`` to
:mod:`app.modules.requests.service`. Mutations run inside the existing Prompt 01
HTTP idempotency context, which owns the transaction and commits the business
effect and the replay record together.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from app.core.errors import BadRequest, Forbidden
from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.pagination import SORT_CREATED_DESC, CursorCodec
from app.core.uow import TransactionSession, UnitOfWork
from app.modules.auth.router import Current
from app.modules.requests.schemas import RequestCreate
from app.modules.requests.service import Principal, RequestService

router = APIRouter(tags=["requests"])

Key = Annotated[str | None, Header(alias="Idempotency-Key")]

#: Status filters the binding listing exposes (persisted states only).
LISTABLE_STATUSES: frozenset[str] = frozenset(
    {"PENDING", "ACCEPTED", "REJECTED", "WITHDRAWN", "EXPIRED"}
)


def service(request: Request) -> RequestService:
    return RequestService(
        request.app.state.sessionmaker,
        request.app.state.clock,
        request.app.state.settings_service,
        deployment_payment_mode=request.app.state.settings.payment_mode.value,
        mock_allowed=request.app.state.settings.app_env.value != "prod",
    )


Svc = Annotated[RequestService, Depends(service)]


def codec_for(request: Request) -> CursorCodec:
    settings = request.app.state.settings
    return CursorCodec(
        settings.app_secret.get_secret_value(),
        ttl_seconds=settings.pagination_cursor_ttl_seconds,
    )


def principal_of(current: Any) -> Principal:
    user, session_row, _roles = current
    return Principal(user_id=uuid.UUID(str(user.id)), session_id=uuid.UUID(str(session_row.id)))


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
# Send a request (employer)
# ---------------------------------------------------------------------------


@router.post("/jobs/{job_id}/requests", status_code=201)
async def create_request(
    job_id: uuid.UUID,
    body: RequestCreate,
    request: Request,
    current: Current,
    svc: Svc,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Offer one worker this listing; the offered terms and mode are captured."""
    principal = principal_of(current)

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await svc.create_request(
            session,
            principal=principal,
            job_id=job_id,
            worker_user_id=body.worker_id,
            source=body.source,
        )

    return await mutate(
        request,
        scope=principal.user_id,
        key=idempotency_key,
        body={"job_id": str(job_id), **body.model_dump(mode="json")},
        route="requests.create",
        status_code=201,
        work=work,
    )


# ---------------------------------------------------------------------------
# Accept / reject (worker)
# ---------------------------------------------------------------------------


@router.post("/requests/{request_id}/accept", status_code=200)
async def accept_request(
    request_id: uuid.UUID,
    request: Request,
    current: Current,
    svc: Svc,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Accept one live offer. RECORD_ONLY books it; ESCROW fails closed."""
    principal = principal_of(current)

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await svc.accept(session, principal=principal, request_id=request_id)

    return await mutate(
        request,
        scope=principal.user_id,
        key=idempotency_key,
        body={"request_id": str(request_id)},
        route="requests.accept",
        status_code=200,
        work=work,
    )


@router.post("/requests/{request_id}/reject", status_code=200)
async def reject_request(
    request_id: uuid.UUID,
    request: Request,
    current: Current,
    svc: Svc,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Decline one live offer. No Honour penalty and no adverse statistic."""
    principal = principal_of(current)

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await svc.reject(session, principal=principal, request_id=request_id)

    return await mutate(
        request,
        scope=principal.user_id,
        key=idempotency_key,
        body={"request_id": str(request_id)},
        route="requests.reject",
        status_code=200,
        work=work,
    )


# ---------------------------------------------------------------------------
# Withdraw (employer)
# ---------------------------------------------------------------------------


@router.post("/jobs/{job_id}/requests/{request_id}/withdraw", status_code=200)
async def withdraw_request(
    job_id: uuid.UUID,
    request_id: uuid.UUID,
    request: Request,
    current: Current,
    svc: Svc,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Withdraw a pending offer the caller's own listing carries."""
    principal = principal_of(current)

    async def work(session: TransactionSession) -> dict[str, Any]:
        return await svc.withdraw(
            session, principal=principal, job_id=job_id, request_id=request_id
        )

    return await mutate(
        request,
        scope=principal.user_id,
        key=idempotency_key,
        body={"job_id": str(job_id), "request_id": str(request_id)},
        route="requests.withdraw",
        status_code=200,
        work=work,
    )


# ---------------------------------------------------------------------------
# Reading (participant)
# ---------------------------------------------------------------------------


@router.get("/me/requests")
async def my_requests(
    request: Request,
    current: Current,
    svc: Svc,
    role: Literal["worker", "employer"] = Query(default="worker"),
    status: str | None = Query(default=None, max_length=200),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> JSONResponse:
    """The caller's own requests: incoming for a worker, outgoing for an employer."""
    _require_role(current, role)
    principal = principal_of(current)
    now = request.app.state.clock.now()
    codec = codec_for(request)
    statuses = _statuses(status)
    filters = {"purpose": "me_requests", "role": role, "statuses": list(statuses or ())}
    cursor_keys: tuple[dt.datetime, uuid.UUID] | None = None
    if cursor:
        decoded = codec.decode(
            cursor,
            sort=SORT_CREATED_DESC,
            filters=filters,
            now=now,
            caller=str(principal.user_id),
        )
        cursor_keys = (decoded.created_at, decoded.row_id)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        page = await svc.list_requests(
            uow.session,
            principal=principal,
            role=role,
            statuses=statuses,
            before=cursor_keys,
            limit=limit,
        )
    next_cursor = None
    if page["has_more"] and page["next_keys"] is not None:
        sent_at, row_id = page["next_keys"]
        next_cursor = codec.encode(
            created_at=sent_at,
            row_id=row_id,
            sort=SORT_CREATED_DESC,
            filters=filters,
            now=now,
            caller=str(principal.user_id),
        )
    response = JSONResponse(
        content={
            "items": [jsonable(item) for item in page["items"]],
            "role": page["role"],
            "direction": page["direction"],
            "next_cursor": next_cursor,
            "has_more": page["has_more"],
            "limit": limit,
        }
    )
    no_store(response)
    return response


def _statuses(raw: str | None) -> tuple[str, ...] | None:
    """Parse the comma-separated status filter against the allowlist."""
    if raw is None or not raw.strip():
        return None
    values = tuple(value.strip() for value in raw.split(",") if value.strip())
    unknown = [value for value in values if value not in LISTABLE_STATUSES]
    if unknown:
        raise BadRequest(details={"reason": "invalid_status_filter", "unknown": unknown})
    return values


def _require_role(current: Any, role: str) -> None:
    """Defence in depth for a role-scoped read (services re-check under the UoW)."""
    _user, _session_row, roles = current
    if not any(item.role == role and item.role_status == "active" for item in roles):
        raise Forbidden(details={"reason": "role_not_active"})


__all__ = ["router"]
