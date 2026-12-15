"""Authenticated payment and RECORD_ONLY HTTP boundaries."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.core.config import AppEnv
from app.core.errors import Forbidden, NotFound, ValidationFailed
from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import ExternalPaymentRecord, PaymentOperation
from app.modules.auth.router import Current
from app.modules.payments import service
from app.modules.payments.schemas import (
    ExternalDeclarationCreate,
    PayoutAccountStart,
)

router = APIRouter(tags=["payments"])
Key = Annotated[str | None, Header(alias="Idempotency-Key")]


def _principal(current: Any) -> uuid.UUID:
    user, _session, _roles = current
    return uuid.UUID(str(user.id))


def _require_worker(current: Any) -> None:
    if not any(role.role == "worker" and role.role_status == "active" for role in current[2]):
        raise Forbidden(details={"reason": "worker_role_not_active"})


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _jsonable(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


async def _mutate(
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
    response = JSONResponse(content=result.body, status_code=result.status_code)
    _private(response)
    return response


@router.post("/webhooks/payments/{provider}", status_code=202)
async def payment_webhook(
    provider: str,
    request: Request,
    x_mokama_timestamp: Annotated[str, Header(alias="X-Mokama-Timestamp")],
    x_mokama_signature: Annotated[str, Header(alias="X-Mokama-Signature")],
) -> JSONResponse:
    if provider != "mock" or AppEnv(request.app.state.settings.app_env) is AppEnv.PROD:
        raise NotFound()
    if len(x_mokama_signature) != 64:
        raise ValidationFailed(details={"reason": "webhook_signature_invalid"})
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > service.WEBHOOK_MAX_BYTES:
            raise ValidationFailed(details={"reason": "webhook_body_too_large"})
    result = await service.receive_webhook(
        request.app.state.sessionmaker,
        settings=request.app.state.settings,
        clock=request.app.state.clock,
        timestamp=x_mokama_timestamp,
        signature=x_mokama_signature,
        body=bytes(body),
    )
    response = JSONResponse(result, status_code=202)
    _private(response)
    return response


@router.post("/me/payout-account", status_code=202)
async def payout_account_start(
    body: PayoutAccountStart,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_worker(current)
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="payments.payout.start",
        body=body.model_dump(mode="json"),
        status_code=202,
        work=lambda session: service.payout_account_start(
            session,
            user_id=user_id,
            payout_type=body.payout_type,
            masked_identifier=body.masked_identifier,
            now=request.app.state.clock.now(),
        ),
    )


@router.get("/me/payout-account")
async def payout_account_get(request: Request, current: Current) -> JSONResponse:
    _require_worker(current)
    result = await service.payout_account_get(
        request.app.state.sessionmaker, user_id=_principal(current)
    )
    response = JSONResponse(_jsonable(result))
    _private(response)
    return response


@router.post("/me/payout-account/refresh")
async def payout_account_refresh(
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_worker(current)
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="payments.payout.refresh",
        body={},
        work=lambda session: service.payout_account_refresh(session, user_id=user_id),
    )


async def _declare(
    unit_id: uuid.UUID,
    unit_type: str,
    body: ExternalDeclarationCreate,
    request: Request,
    current: Current,
    idempotency_key: Key,
) -> JSONResponse:
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route=f"payments.external.declare.{unit_type}",
        body={"unit_id": str(unit_id), **body.model_dump(mode="json")},
        status_code=201,
        work=lambda session: service.declare_external_payment(
            session,
            actor_id=user_id,
            unit_id=unit_id,
            unit_type=unit_type,
            body=body,
            now=request.app.state.clock.now(),
        ),
    )


@router.post("/work-days/{work_day_id}/external-payments", status_code=201)
async def declare_work_day_payment(
    work_day_id: uuid.UUID,
    body: ExternalDeclarationCreate,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _declare(work_day_id, "work_day", body, request, current, idempotency_key)


@router.post("/sessions/{session_id}/external-payments", status_code=201)
async def declare_session_payment(
    session_id: uuid.UUID,
    body: ExternalDeclarationCreate,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _declare(session_id, "session", body, request, current, idempotency_key)


async def _respond(
    declaration_id: uuid.UUID,
    decision: str,
    request: Request,
    current: Current,
    idempotency_key: Key,
) -> JSONResponse:
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route=f"payments.external.respond.{decision}",
        body={"declaration_id": str(declaration_id), "decision": decision},
        work=lambda session: service.respond_external_payment(
            session,
            actor_id=user_id,
            declaration_id=declaration_id,
            decision=decision,
            now=request.app.state.clock.now(),
        ),
    )


@router.post("/external-payments/{declaration_id}/confirm")
async def confirm_external_payment(
    declaration_id: uuid.UUID,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _respond(declaration_id, "confirm", request, current, idempotency_key)


@router.post("/external-payments/{declaration_id}/contest")
async def contest_external_payment(
    declaration_id: uuid.UUID,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _respond(declaration_id, "contest", request, current, idempotency_key)


@router.get("/me/payments")
async def payment_history(request: Request, current: Current) -> JSONResponse:
    user_id = _principal(current)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        operations = (
            await uow.session.execute(
                select(PaymentOperation, BookingAssignment)
                .join(BookingAssignment, PaymentOperation.assignment_id == BookingAssignment.id)
                .where(
                    (BookingAssignment.worker_id == user_id)
                    | (BookingAssignment.employer_id == user_id)
                )
                .order_by(PaymentOperation.created_at.desc())
                .limit(100)
            )
        ).all()
        records = (
            await uow.session.execute(
                select(ExternalPaymentRecord, BookingAssignment)
                .join(
                    BookingAssignment, ExternalPaymentRecord.assignment_id == BookingAssignment.id
                )
                .where(
                    (BookingAssignment.worker_id == user_id)
                    | (BookingAssignment.employer_id == user_id)
                )
                .order_by(ExternalPaymentRecord.updated_at.desc())
                .limit(100)
            )
        ).all()
        items = [
            {
                "id": row.id,
                "kind": row.kind,
                "status": row.status,
                "amount_paise": row.requested_amount_paise,
                "currency": "INR",
                "created_at": row.created_at,
            }
            for row, _assignment in operations
        ] + [
            {
                "id": row.id,
                "kind": "RECORD_ONLY",
                "status": row.state,
                "amount_paise": row.agreed_due_paise,
                "confirmed_total_paise": row.confirmed_total_paise,
                "balance_paise": row.balance_paise,
                "currency": "INR",
                "created_at": row.created_at,
            }
            for row, _assignment in records
        ]
    items.sort(key=lambda item: item["created_at"], reverse=True)
    response = JSONResponse(_jsonable({"items": items[:100]}))
    _private(response)
    return response
