"""Prompt 06 administrative HTTP endpoints (no generic execution endpoint)."""

import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.security import hmac_sha256
from app.core.uow import TransactionSession, UnitOfWork
from app.modules.admin_auth.audit import audit
from app.modules.admin_auth.permissions import ACCOUNTS, REVIEW, SETTINGS
from app.modules.admin_auth.router import Service, Strict, authorized
from app.modules.admin_auth.service import Principal
from app.modules.admin_console import repository, settings
from app.modules.admin_console.accounts import Accounts
from app.modules.admin_console.reviews import Reviews, permission
from app.modules.reference.settings_service import publish_invalidation

router = APIRouter(prefix="/admin", tags=["administration"])
AccountRead = Annotated[Principal, Depends(authorized(ACCOUNTS))]
AccountWrite = Annotated[Principal, Depends(authorized(ACCOUNTS, recent=True))]
SettingsRead = Annotated[Principal, Depends(authorized(SETTINGS))]
SettingsWrite = Annotated[Principal, Depends(authorized(SETTINGS, recent=True))]
Key = Annotated[str | None, Header(alias="Idempotency-Key")]
Role = Literal["worker", "employer"]
AdminRole = Literal["super_admin", "moderator", "support"]


class Reason(Strict):
    reason_code: str = Field(pattern=r"^[a-z][a-z0-9_]{2,47}$")


class Provision(Reason):
    email: str = Field(max_length=255, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    full_name: str = Field(min_length=2, max_length=200, pattern=r"\S")
    role: Literal["support"] = "support"


class AccountPatch(Reason):
    full_name: str | None = Field(default=None, min_length=2, max_length=200, pattern=r"\S")
    role: AdminRole | None = None


class Grant(Reason):
    role: Literal["moderator", "super_admin"]


class SettingBody(Reason):
    value: Any


class Decision(Reason):
    explanation: SecretStr | None = Field(default=None, max_length=500)
    assessed_evidence_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)


async def mutate(
    request: Request,
    principal: Principal,
    key: Key,
    body: Any,
    route: str,
    work: Callable[[TransactionSession], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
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


@router.get("/admin-users")
async def administrators(svc: Service, principal: AccountRead) -> dict[str, Any]:
    return {"items": await Accounts(svc).read(principal, None)}


@router.get("/admin-users/{target}")
async def administrator(target: uuid.UUID, svc: Service, principal: AccountRead) -> dict[str, Any]:
    return (await Accounts(svc).read(principal, target))[0]


@router.post("/admin-users", status_code=201)
async def provision(body: Provision, svc: Service, principal: AccountWrite) -> dict[str, Any]:
    return await Accounts(svc).provision(
        principal, body.email.casefold(), body.full_name.strip(), body.role, body.reason_code
    )


@router.patch("/admin-users/{target}")
async def edit(
    target: uuid.UUID, body: AccountPatch, svc: Service, principal: AccountWrite
) -> dict[str, Any]:
    return await Accounts(svc).update(
        principal,
        target,
        body.reason_code,
        role=body.role,
        name=body.full_name.strip() if body.full_name else None,
    )


@router.post("/admin-users/{target}/disable")
async def disable(
    target: uuid.UUID, body: Reason, svc: Service, principal: AccountWrite
) -> dict[str, Any]:
    return await Accounts(svc).update(principal, target, body.reason_code, status="disabled")


@router.post("/admin-users/{target}/enable")
async def enable(
    target: uuid.UUID, body: Reason, svc: Service, principal: AccountWrite
) -> dict[str, Any]:
    return await Accounts(svc).update(principal, target, body.reason_code, status="active")


@router.post("/admin-users/{target}/role-grants", status_code=201)
async def request_grant(
    target: uuid.UUID, body: Grant, svc: Service, principal: AccountWrite
) -> dict[str, str]:
    return await Accounts(svc).grant(
        principal, target, body.role, body.reason_code, action="request"
    )


@router.post("/admin-users/{target}/role-grants/{approval_id}/{action}")
async def act_on_grant(
    target: uuid.UUID,
    approval_id: uuid.UUID,
    action: Literal["approve", "reject", "execute"],
    body: Grant,
    svc: Service,
    principal: AccountWrite,
) -> dict[str, str]:
    return await Accounts(svc).grant(
        principal, target, body.role, body.reason_code, action=action, approval_id=approval_id
    )


@router.get("/settings")
async def read_settings(svc: Service, principal: SettingsRead) -> dict[str, Any]:
    async with UnitOfWork(svc.sessions) as uow:
        actor, _ = await svc.authorize(uow.session, principal, SETTINGS)
        result = await settings.read(uow.session)
        audit(
            uow.session,
            actor=actor.id,
            action="admin.settings_read",
            entity="setting",
            target=actor.id,
            now=svc.clock.now(),
        )
    return {"items": result}


@router.put("/settings/{key}")
async def update_setting(
    key: str,
    body: SettingBody,
    request: Request,
    svc: Service,
    principal: SettingsWrite,
    idempotency_key: Key = None,
) -> dict[str, Any]:
    async def work(session: TransactionSession) -> dict[str, Any]:
        _, sid = await svc.authorize(session, principal, SETTINGS, recent=True)
        return await settings.write(session, sid.id, key, body.value, body.reason_code)

    result = await mutate(
        request, principal, idempotency_key, body.model_dump(), "admin.settings", work
    )
    request.app.state.settings_service.invalidate()
    await publish_invalidation(request.app.state.redis)
    return result


# ---------------------------------------------------------------------------
# Matching debug (Prompt 11): the reviewer-only score-breakdown mirror
# ---------------------------------------------------------------------------


@router.get("/workers/search")
async def matching_debug_search(
    request: Request,
    svc: Service,
    principal: Annotated[Principal, Depends(authorized(REVIEW))],
    purpose: Literal["blast_or_interest"] = Query(default="blast_or_interest"),
    trade_id: uuid.UUID | None = Query(default=None),
    district_id: uuid.UUID | None = Query(default=None),
    block_id: uuid.UUID | None = Query(default=None),
    pincode: str | None = Query(default=None, min_length=6, max_length=6),
    min_honour: int | None = Query(default=None, ge=0, le=100),
    available_only: bool = Query(default=False),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> JSONResponse:
    """Admin matching debug: the employer candidate mirror plus score breakdown.

    Reviewer authority (``review.standard``: moderator and super_admin) only —
    support access is denied. Anchors on explicit filters only, so the debug
    view never invents geography the reviewer did not ask for.
    """
    from app.core.errors import BadRequest
    from app.core.pagination import SORT_SCORE_UPDATED_DESC
    from app.core.uow import UnitOfWork as _UnitOfWork
    from app.modules.discovery.router import codec_for, jsonable, no_store
    from app.modules.discovery.service import (
        DiscoveryService,
        search_filters,
    )

    now = svc.clock.now()
    codec = codec_for(request)
    filters = search_filters(
        admin=True,
        job_id=None,
        trade_id=trade_id,
        district_id=district_id,
        block_id=block_id,
        pincode=pincode,
        min_honour=min_honour,
        available_only=available_only,
    )
    cursor_keys: tuple[float, Any, uuid.UUID] | None = None
    if cursor:
        decoded = codec.decode(
            cursor,
            sort=SORT_SCORE_UPDATED_DESC,
            filters=filters,
            now=now,
            caller=str(principal.session),
        )
        if decoded.numeric is None:
            raise BadRequest(details={"reason": "cursor_sort_mismatch"})
        cursor_keys = (decoded.numeric, decoded.created_at, decoded.row_id)

    discovery = DiscoveryService(
        request.app.state.sessionmaker, svc.clock, request.app.state.settings_service
    )
    async with _UnitOfWork(request.app.state.sessionmaker) as uow:
        page = await discovery.search(
            uow.session,
            actor_user_id=principal.actor,
            job_id=None,
            trade_id=trade_id,
            district_id=district_id,
            block_id=block_id,
            pincode=pincode,
            min_honour=min_honour,
            available_only=available_only,
            admin=True,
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
            caller=str(principal.session),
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


def review_router(kind: str) -> APIRouter:
    sub = APIRouter(prefix=f"/{kind}")
    read_auth = Depends(authorized(permission(kind)))
    decision_auth = Depends(authorized(permission(kind), recent=kind == "phone-recoveries"))

    @sub.get("", name=f"list_{kind}")
    async def queue(
        request: Request,
        svc: Service,
        principal: Annotated[Principal, read_auth],
        role: Role | None = None,
        flagged: bool | None = None,
        older_seconds: Annotated[int | None, Query(ge=0, le=31536000)] = None,
        cursor: str | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> dict[str, Any]:
        return await Reviews(svc, request.app.state.settings_service).queue(
            principal,
            kind,
            limit=limit,
            cursor=cursor,
            role=role,
            older_seconds=older_seconds,
            flagged=flagged,
        )

    @sub.get("/{target}", name=f"detail_{kind}")
    async def detail(
        target: uuid.UUID,
        request: Request,
        svc: Service,
        principal: Annotated[Principal, read_auth],
    ) -> dict[str, Any]:
        return await Reviews(svc, request.app.state.settings_service).detail(
            principal, kind, target
        )

    @sub.get("/{target}/evidence/{evidence_id}/url", name=f"evidence_{kind}")
    async def evidence(
        target: uuid.UUID,
        evidence_id: uuid.UUID,
        request: Request,
        svc: Service,
        principal: Annotated[Principal, read_auth],
    ) -> dict[str, Any]:
        return await Reviews(svc, request.app.state.settings_service).evidence(
            principal, kind, target, evidence_id
        )

    @sub.post("/{target}/{decision}", name=f"decide_{kind}")
    async def decide(
        target: uuid.UUID,
        decision: Literal["approve", "reject"],
        body: Decision,
        request: Request,
        svc: Service,
        principal: Annotated[Principal, decision_auth],
        idempotency_key: Key = None,
    ) -> dict[str, Any]:
        review = Reviews(svc, request.app.state.settings_service)
        await review.check_scope(principal, kind, target)
        explanation = body.explanation.get_secret_value() if body.explanation else None

        async def work(session: TransactionSession) -> dict[str, Any]:
            return await review.decide(
                session,
                principal,
                kind,
                target,
                accept=decision == "approve",
                reason=body.reason_code,
                explanation=explanation,
                assessed=body.assessed_evidence_ids,
            )

        payload = {
            **body.model_dump(mode="json", exclude={"explanation"}),
            "explanation": hmac_sha256(svc.settings.app_secret.get_secret_value(), explanation)
            if explanation is not None
            else None,
        }
        return await mutate(
            request, principal, idempotency_key, payload, f"admin.review.{kind}", work
        )

    return sub


for review_kind in repository.QUEUES:
    router.include_router(review_router(review_kind))
