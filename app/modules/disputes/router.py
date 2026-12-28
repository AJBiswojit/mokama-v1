"""Disputes HTTP surface (Prompt 17).

User routes authenticate through the OD-8 restricted dependency so suspended
parties keep access to their own disputes/evidence while every other route
keeps the standard active-only authentication. Admin mutations re-authorize
inside the mutation transaction (role, session and recent TOTP) exactly like
the payments console, so a revocation between dependency and execution can
never reach adjudication.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.core.errors import NotFound
from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.identity import AdminUser
from app.modules.admin_auth.permissions import DISPUTES, DISPUTES_READ
from app.modules.admin_auth.router import authorized
from app.modules.admin_auth.service import Principal
from app.modules.auth.router import RestrictedCurrent
from app.modules.disputes import service
from app.modules.disputes.schemas import (
    AdminAssign,
    AdminDecide,
    AdminDecisionCheck,
    AdminMessageCreate,
    DisputeEvidenceCreate,
    DisputeMessageCreate,
    DisputeRaise,
)
from app.modules.users.router import Files

router = APIRouter(tags=["disputes"])
Key = Annotated[str | None, Header(alias="Idempotency-Key")]


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _user_id(current: Any) -> uuid.UUID:
    user, _session, _roles = current
    return uuid.UUID(str(user.id))


async def _user_mutate(
    request: Request,
    *,
    user_id: uuid.UUID,
    key: Key,
    route: str,
    body: dict[str, Any],
    work: Any,
    status_code: int = 200,
) -> JSONResponse:
    context = IdempotencyContext(
        key=validate_key(key),
        scope=user_id,
        route=route,
        request_hash=request_fingerprint(
            scope=user_id,
            method=request.method,
            route=route,
            path_params=request.path_params,
            body=body,
        ),
    )

    async def operation(session: Any) -> EndpointResult:
        transaction = TransactionSession(session)
        return EndpointResult(status_code=status_code, body=_jsonable(await work(transaction)))

    result = await context.execute(
        store=request.app.state.idempotency_store,
        sessionmaker=request.app.state.sessionmaker,
        work=operation,
        settings=request.app.state.settings,
        clock=request.app.state.clock,
    )
    response = JSONResponse(content=result.body, status_code=result.status_code)
    _private(response)
    return response


async def _admin_mutate(
    request: Request,
    *,
    principal: Principal,
    key: Key,
    route: str,
    body: dict[str, Any],
    work: Any,
    status_code: int = 200,
) -> JSONResponse:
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

    async def operation(session: Any) -> EndpointResult:
        transaction = TransactionSession(session)
        from app.modules.admin_auth import repository as admin_repo
        from app.modules.admin_auth.router import service as admin_auth_service

        await admin_repo.lock_admin_changes(transaction)
        await admin_auth_service(request).authorize(transaction, principal, DISPUTES, recent=True)
        return EndpointResult(status_code=status_code, body=_jsonable(await work(transaction)))

    result = await context.execute(
        store=request.app.state.idempotency_store,
        sessionmaker=request.app.state.sessionmaker,
        work=operation,
        settings=request.app.state.settings,
        clock=request.app.state.clock,
    )
    response = JSONResponse(content=result.body, status_code=result.status_code)
    _private(response)
    return response


def _settings(request: Request) -> Any:
    return request.app.state.settings_service


def _now(request: Request) -> Any:
    return request.app.state.clock.now()


async def _admin_role(session: Any, actor_id: uuid.UUID) -> str:
    role = await session.scalar(select(AdminUser.role).where(AdminUser.id == actor_id))
    return str(role or "")


# ---------------------------------------------------------------------------
# User routes
# ---------------------------------------------------------------------------


@router.post("/disputes", status_code=201)
async def raise_dispute(
    body: DisputeRaise,
    request: Request,
    current: RestrictedCurrent,
    idempotency_key: Key = None,
) -> JSONResponse:
    user_id = _user_id(current)
    return await _user_mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="disputes.raise",
        body=body.model_dump(mode="json"),
        work=lambda session: service.raise_dispute(
            session,
            actor_id=user_id,
            unit_type=body.unit_type,
            unit_id=body.unit_id,
            kind=body.kind,
            category=body.category,
            description=body.description,
            now=_now(request),
            settings=_settings(request),
        ),
        status_code=201,
    )


@router.get("/me/disputes")
async def my_disputes(
    request: Request, current: RestrictedCurrent, response: Response
) -> JSONResponse:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        result = await service.list_mine(uow.session, _user_id(current))
    out = JSONResponse(_jsonable(result))
    _private(out)
    return out


@router.get("/disputes/{dispute_id}")
async def dispute_detail(
    dispute_id: uuid.UUID, request: Request, current: RestrictedCurrent
) -> JSONResponse:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        result = await service.get_for_party(uow.session, dispute_id, user_id=_user_id(current))
    out = JSONResponse(_jsonable(result))
    _private(out)
    return out


@router.post("/disputes/{dispute_id}/messages", status_code=201)
async def post_message(
    dispute_id: uuid.UUID,
    body: DisputeMessageCreate,
    request: Request,
    current: RestrictedCurrent,
    idempotency_key: Key = None,
) -> JSONResponse:
    user_id = _user_id(current)

    async def work(session: TransactionSession) -> dict[str, Any]:
        dispute = await service._lock_dispute(session, dispute_id)
        role = service._party_role(dispute, user_id)
        if role is None:
            raise NotFound()
        return await service.add_message(
            session,
            dispute_id,
            author_id=user_id,
            author_type=role,
            body=body.body,
            now=_now(request),
        )

    return await _user_mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="disputes.message",
        body=body.model_dump(mode="json"),
        work=work,
        status_code=201,
    )


@router.post("/disputes/{dispute_id}/evidence", status_code=201)
async def post_evidence(
    dispute_id: uuid.UUID,
    body: DisputeEvidenceCreate,
    request: Request,
    current: RestrictedCurrent,
    idempotency_key: Key = None,
) -> JSONResponse:
    user_id = _user_id(current)
    settings = request.app.state.settings
    return await _user_mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="disputes.evidence",
        body=body.model_dump(mode="json"),
        work=lambda session: service.attach_evidence(
            session,
            dispute_id,
            actor_id=user_id,
            file_id=body.file_id,
            note=body.note,
            now=_now(request),
            production=settings.app_env.value == "prod",
        ),
        status_code=201,
    )


@router.get("/disputes/{dispute_id}/evidence/{evidence_id}/url")
async def dispute_evidence_url(
    dispute_id: uuid.UUID,
    evidence_id: uuid.UUID,
    request: Request,
    current: RestrictedCurrent,
    files: Files,
) -> JSONResponse:
    settings = request.app.state.settings
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        target = await service.resolve_evidence_download(
            uow.session,
            dispute_id,
            evidence_id,
            actor_id=_user_id(current),
            admin_role=None,
            production=settings.app_env.value == "prod",
            storage_backend=settings.storage_backend.value,
        )
    # OD-7: only the metadata-sanitized derivative is ever signed/served.
    key = await service.ensure_evidence_display_key(
        request.app.state.sessionmaker, target, storage=files.storage
    )
    until = int(_now(request).timestamp()) + 60
    url = await files.storage.download_url(target["file_id"], key, until, None)
    result = {"download_url": url, "expires_at": str(until)}
    out = JSONResponse(_jsonable(result))
    _private(out)
    return out


# ---------------------------------------------------------------------------
# Admin routes
# ---------------------------------------------------------------------------

DisputeRead = Annotated[Principal, Depends(authorized(DISPUTES_READ))]
DisputeManage = Annotated[Principal, Depends(authorized(DISPUTES))]
DisputeRecent = Annotated[Principal, Depends(authorized(DISPUTES, recent=True))]


@router.get("/admin/disputes/alerts")
async def admin_dispute_alerts(request: Request, principal: DisputeRead) -> JSONResponse:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        result = await service.admin_alerts_list(uow.session, actor_id=principal.actor)
    out = JSONResponse(_jsonable(result))
    _private(out)
    return out


@router.get("/admin/disputes")
async def admin_dispute_queue(
    request: Request,
    principal: DisputeRead,
    status: str | None = None,
    assigned: str | None = None,
) -> JSONResponse:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        admin = await _admin_role(uow.session, principal.actor)
        result = await service.admin_queue(
            uow.session,
            actor_id=principal.actor,
            actor_role=str(admin or ""),
            status=status,
            assigned=assigned,
        )
    out = JSONResponse(_jsonable(result))
    _private(out)
    return out


@router.get("/admin/disputes/{dispute_id}")
async def admin_dispute_detail(
    dispute_id: uuid.UUID, request: Request, principal: DisputeRead
) -> JSONResponse:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        admin = await _admin_role(uow.session, principal.actor)
        result = await service.admin_detail(uow.session, dispute_id, actor_role=str(admin or ""))
    out = JSONResponse(_jsonable(result))
    _private(out)
    return out


@router.post("/admin/disputes/{dispute_id}/assign")
async def admin_assign(
    dispute_id: uuid.UUID,
    body: AdminAssign,
    request: Request,
    principal: DisputeManage,
) -> JSONResponse:
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        result = await service.assign(
            uow.session,
            dispute_id,
            admin_id=body.admin_id,
            actor_id=principal.actor,
            now=_now(request),
        )
    out = JSONResponse(_jsonable(result))
    _private(out)
    return out


@router.post("/admin/disputes/{dispute_id}/messages", status_code=201)
async def admin_message(
    dispute_id: uuid.UUID,
    body: AdminMessageCreate,
    request: Request,
    principal: DisputeManage,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _admin_mutate(
        request,
        principal=principal,
        key=idempotency_key,
        route="admin.disputes.message",
        body=body.model_dump(mode="json"),
        work=lambda session: service.add_message(
            session,
            dispute_id,
            author_id=principal.actor,
            author_type="admin",
            body=body.body,
            now=_now(request),
        ),
        status_code=201,
    )


@router.post("/admin/disputes/{dispute_id}/decide")
async def admin_decide(
    dispute_id: uuid.UUID,
    body: AdminDecide,
    request: Request,
    principal: DisputeRecent,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _admin_mutate(
        request,
        principal=principal,
        key=idempotency_key,
        route="admin.disputes.decide",
        body=body.model_dump(mode="json"),
        work=lambda session: service.decide(
            session,
            dispute_id,
            actor_id=principal.actor,
            body=body,
            now=_now(request),
            settings=_settings(request),
        ),
    )


@router.post("/admin/disputes/{dispute_id}/decisions/{approval_id}/approve")
async def admin_decision_approve(
    dispute_id: uuid.UUID,
    approval_id: uuid.UUID,
    body: AdminDecisionCheck,
    request: Request,
    principal: DisputeRecent,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _admin_mutate(
        request,
        principal=principal,
        key=idempotency_key,
        route="admin.disputes.decision.approve",
        body=body.model_dump(mode="json"),
        work=lambda session: service.check_decision(
            session,
            dispute_id,
            approval_id,
            actor_id=principal.actor,
            accept=True,
            now=_now(request),
        ),
    )


@router.post("/admin/disputes/{dispute_id}/decisions/{approval_id}/reject")
async def admin_decision_reject(
    dispute_id: uuid.UUID,
    approval_id: uuid.UUID,
    body: AdminDecisionCheck,
    request: Request,
    principal: DisputeRecent,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _admin_mutate(
        request,
        principal=principal,
        key=idempotency_key,
        route="admin.disputes.decision.reject",
        body=body.model_dump(mode="json"),
        work=lambda session: service.check_decision(
            session,
            dispute_id,
            approval_id,
            actor_id=principal.actor,
            accept=False,
            now=_now(request),
        ),
    )


@router.post("/admin/disputes/{dispute_id}/decisions/{approval_id}/execute")
async def admin_decision_execute(
    dispute_id: uuid.UUID,
    approval_id: uuid.UUID,
    body: AdminDecisionCheck,
    request: Request,
    principal: DisputeRecent,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _admin_mutate(
        request,
        principal=principal,
        key=idempotency_key,
        route="admin.disputes.decision.execute",
        body=body.model_dump(mode="json"),
        work=lambda session: service.execute_decision(
            session,
            dispute_id,
            approval_id,
            actor_id=principal.actor,
            now=_now(request),
            settings=_settings(request),
        ),
    )


@router.get("/admin/disputes/{dispute_id}/evidence/{evidence_id}/url")
async def admin_evidence_url(
    dispute_id: uuid.UUID,
    evidence_id: uuid.UUID,
    request: Request,
    principal: DisputeRead,
    files: Files,
) -> JSONResponse:
    settings = request.app.state.settings
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        admin_role = await _admin_role(uow.session, principal.actor)
        target = await service.resolve_evidence_download(
            uow.session,
            dispute_id,
            evidence_id,
            actor_id=principal.actor,
            admin_role=str(admin_role or ""),
            production=settings.app_env.value == "prod",
            storage_backend=settings.storage_backend.value,
        )
    # OD-7: adjudication roles also receive only the sanitized derivative;
    # the private original has no serving path.
    key = await service.ensure_evidence_display_key(
        request.app.state.sessionmaker, target, storage=files.storage
    )
    until = int(_now(request).timestamp()) + 60
    url = await files.storage.download_url(target["file_id"], key, until, None)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        service.audit_evidence_access(uow.session, target, now=_now(request))
    result = {"download_url": url, "expires_at": str(until)}
    out = JSONResponse(_jsonable(result))
    _private(out)
    return out
