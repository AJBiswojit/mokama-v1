"""Authenticated payment and RECORD_ONLY HTTP boundaries."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Response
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
from app.db.models.payments import ExternalPaymentRecord, FundingOrder, PaymentOperation
from app.modules.admin_auth.permissions import PAYMENTS, PAYMENTS_READ
from app.modules.admin_auth.router import authorized
from app.modules.admin_auth.service import Principal
from app.modules.auth.router import Current, RestrictedCurrent
from app.modules.payments import service
from app.modules.payments.schemas import (
    ExternalDeclarationCreate,
    FinancialRetry,
    ManualFinancial,
    PayoutAccountStart,
    TopupCreate,
)

router = APIRouter(tags=["payments"])
dev_router = APIRouter(tags=["synthetic provider"])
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
    admin_principal: Principal | None = None,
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
        if admin_principal is not None:
            from app.modules.admin_auth import repository as admin_repo
            from app.modules.admin_auth.router import service as admin_auth_service

            # The dependency authenticates before idempotency reservation. Recheck
            # role and the exact session's recent TOTP under the mutation's locks:
            # revocation/expiry between those transactions must not reach money.
            # The shared advisory lock precedes account/session locks, as it does
            # in administrator role changes and in the financial service itself.
            await admin_repo.lock_admin_changes(transaction)
            await admin_auth_service(request).authorize(
                transaction, admin_principal, PAYMENTS, recent=True
            )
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


@dev_router.post("/dev/mock-provider/pay/{order_id}", status_code=202)
async def mock_pay(order_id: str, request: Request, scenario: str = "success") -> JSONResponse:
    import json

    if AppEnv(request.app.state.settings.app_env) is AppEnv.PROD:
        raise NotFound()
    if scenario not in {"success", "duplicate", "payment_failed", "late", "amount_mismatch"}:
        raise ValidationFailed(details={"reason": "invalid_mock_scenario"})
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        order = await uow.session.scalar(
            select(FundingOrder).where(
                FundingOrder.provider == "mock", FundingOrder.provider_order_id == order_id
            )
        )
        if order is None:
            raise NotFound()
        amount = order.expected_paise
        from app.db.models.payments import PaymentAccount

        account = await uow.session.scalar(
            select(PaymentAccount.provider_account_id)
            .join(BookingAssignment, BookingAssignment.worker_id == PaymentAccount.user_id)
            .where(BookingAssignment.id == order.assignment_id, PaymentAccount.provider == "mock")
        )
    now = request.app.state.clock.now()
    event = {
        "event_id": f"mock:{order_id}:{scenario}",
        "event_type": "payment.failed" if scenario == "payment_failed" else "payment.captured",
        "order_id": order_id,
        "payment_id": f"mock_payment:{order_id}",
        "provider_reference": order_id,
        "amount_paise": amount + 1 if scenario == "amount_mismatch" else amount,
        "currency": "INR",
        "status": "failed" if scenario == "payment_failed" else "captured",
        "occurred_at": (now + dt.timedelta(days=1) if scenario == "late" else now).isoformat(),
    }
    if account is not None:
        event["provider_account_id"] = account
    body = json.dumps(event, separators=(",", ":")).encode()
    timestamp = str(int(now.timestamp()))
    secret = request.app.state.settings.payment_webhook_secret
    if secret is None:
        from app.core.errors import ServiceUnavailable

        raise ServiceUnavailable(details={"reason": "mock_webhook_not_configured"})
    signature = service.webhook_signature(
        secret.get_secret_value(),
        timestamp=timestamp,
        environment=request.app.state.settings.app_env.value,
        body=body,
    )
    result = await service.receive_webhook(
        request.app.state.sessionmaker,
        settings=request.app.state.settings,
        clock=request.app.state.clock,
        timestamp=timestamp,
        signature=signature,
        body=body,
    )
    if scenario == "duplicate":
        await service.receive_webhook(
            request.app.state.sessionmaker,
            settings=request.app.state.settings,
            clock=request.app.state.clock,
            timestamp=timestamp,
            signature=signature,
            body=body,
        )
    response = JSONResponse(result, status_code=202)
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
    current: RestrictedCurrent,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _declare(work_day_id, "work_day", body, request, current, idempotency_key)


@router.post("/sessions/{session_id}/external-payments", status_code=201)
async def declare_session_payment(
    session_id: uuid.UUID,
    body: ExternalDeclarationCreate,
    request: Request,
    current: RestrictedCurrent,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _declare(session_id, "session", body, request, current, idempotency_key)


async def _respond(
    declaration_id: uuid.UUID,
    decision: str,
    request: Request,
    current: RestrictedCurrent,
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
            settings=request.app.state.settings_service,
        ),
    )


@router.post("/external-payments/{declaration_id}/confirm")
async def confirm_external_payment(
    declaration_id: uuid.UUID,
    request: Request,
    current: RestrictedCurrent,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _respond(declaration_id, "confirm", request, current, idempotency_key)


@router.post("/external-payments/{declaration_id}/contest")
async def contest_external_payment(
    declaration_id: uuid.UUID,
    request: Request,
    current: RestrictedCurrent,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _respond(declaration_id, "contest", request, current, idempotency_key)


@router.post(
    "/jobs/{job_id}/funding/orders",
    status_code=202,
    responses={
        200: {"description": "Funding order is ready or already funded."},
        202: {"description": "Funding order is queued; poll the returned tranche status URL."},
    },
)
async def funding_orders(
    job_id: uuid.UUID, request: Request, current: Current, idempotency_key: Key = None
) -> JSONResponse:
    from app.modules.payments.funding import create_orders

    user_id = _principal(current)
    context = IdempotencyContext(
        key=validate_key(idempotency_key),
        scope=user_id,
        route="payments.funding.orders",
        request_hash=request_fingerprint(
            scope=user_id,
            method=request.method,
            route="payments.funding.orders",
            path_params=request.path_params,
            body={},
        ),
    )

    async def operation(session: Any) -> EndpointResult:
        result = await create_orders(
            TransactionSession(session),
            job_id=job_id,
            actor_id=user_id,
            now=request.app.state.clock.now(),
        )
        return EndpointResult(
            status_code=202 if result["status"] == "pending" else 200, body=_jsonable(result)
        )

    result = await context.execute(
        store=request.app.state.idempotency_store,
        sessionmaker=request.app.state.sessionmaker,
        work=operation,
        settings=request.app.state.settings,
        clock=request.app.state.clock,
    )
    response = JSONResponse(result.body, status_code=result.status_code)
    _private(response)
    return response


@router.post("/jobs/{job_id}/funding/topups", status_code=202)
async def funding_topup(
    job_id: uuid.UUID,
    body: TopupCreate,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    from app.modules.payments.tranches import topup

    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="payments.funding.topup",
        body={"job_id": str(job_id), **body.model_dump(mode="json")},
        status_code=202,
        work=lambda session: topup(
            session,
            job_id=job_id,
            actor_id=user_id,
            work_day_id=body.work_day_id,
            session_id=body.session_id,
            amount_paise=body.amount_paise,
            occurrence=body.occurrence,
            now=request.app.state.clock.now(),
        ),
    )


@router.get("/payments/tranches/{tranche_id}")
async def funding_tranche(
    tranche_id: uuid.UUID, request: Request, current: Current
) -> JSONResponse:
    from app.modules.payments.funding import tranche_view

    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        result = await tranche_view(uow.session, tranche_id, _principal(current))
    response = JSONResponse(_jsonable(result))
    _private(response)
    return response


PaymentRead = Annotated[Principal, Depends(authorized(PAYMENTS_READ))]
PaymentManage = Annotated[Principal, Depends(authorized(PAYMENTS, recent=True))]


@router.get("/admin/payments/alerts")
async def admin_payment_alerts(request: Request, principal: PaymentRead) -> JSONResponse:
    from app.modules.payments.admin import alerts

    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        result = await alerts(uow.session, actor=principal.actor)
    response = JSONResponse(_jsonable(result))
    _private(response)
    return response


@router.get("/admin/payments/stuck")
async def admin_payment_stuck(request: Request, principal: PaymentRead) -> JSONResponse:
    from app.modules.payments.admin import stuck

    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        result = await stuck(uow.session, now=request.app.state.clock.now())
    response = JSONResponse(_jsonable(result))
    _private(response)
    return response


@router.get("/admin/payments/reconciliation")
async def admin_reconciliation(
    request: Request, principal: PaymentRead, run_id: uuid.UUID | None = None
) -> JSONResponse:
    from app.modules.payments.admin import reconciliation

    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        result = await reconciliation(uow.session, run_id=run_id)
    response = JSONResponse(_jsonable(result))
    _private(response)
    return response


@router.get("/admin/payments/tranches/{tranche_id}")
async def admin_tranche(
    tranche_id: uuid.UUID, request: Request, principal: PaymentRead
) -> JSONResponse:
    from app.modules.payments.funding import lock_tranche

    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        _, assignment, tranche = await lock_tranche(uow.session, tranche_id)
        rows = (
            (
                await uow.session.execute(
                    select(PaymentOperation)
                    .where(PaymentOperation.tranche_id == tranche.id)
                    .order_by(PaymentOperation.created_at)
                )
            )
            .scalars()
            .all()
        )
        result = {
            "id": str(tranche.id),
            "assignment_id": str(assignment.id),
            "kind": tranche.kind,
            "status": tranche.status,
            "amount_paise": tranche.amount_paise,
            "released_paise": tranche.released_to_worker_paise,
            "refunded_paise": tranche.refunded_to_employer_paise,
            "operations": [
                {
                    "id": str(row.id),
                    "kind": row.kind,
                    "status": row.status,
                    "requested_amount_paise": row.requested_amount_paise,
                    "confirmed_amount_paise": row.confirmed_amount_paise,
                }
                for row in rows
            ],
        }
    response = JSONResponse(_jsonable(result))
    _private(response)
    return response


@router.post("/admin/payments/tranches/{tranche_id}/manual")
async def admin_manual(
    tranche_id: uuid.UUID,
    body: ManualFinancial,
    request: Request,
    principal: PaymentManage,
    idempotency_key: Key = None,
) -> JSONResponse:
    from app.modules.payments.admin import manual

    return await _mutate(
        request,
        user_id=principal.actor,
        key=idempotency_key,
        route="admin.payments.manual",
        body={"tranche_id": str(tranche_id), **body.model_dump(mode="json")},
        admin_principal=principal,
        work=lambda session: manual(
            session,
            tranche_id=tranche_id,
            kind=body.kind,
            amount=body.amount_paise,
            reason=body.reason,
            actor=principal.actor,
            now=request.app.state.clock.now(),
            settings=request.app.state.settings_service,
        ),
    )


@router.post("/admin/payments/approvals/{approval_id}/{action}")
async def admin_financial_decision(
    approval_id: uuid.UUID,
    action: str,
    body: ManualFinancial,
    request: Request,
    principal: PaymentManage,
    idempotency_key: Key = None,
) -> JSONResponse:
    from app.modules.payments.admin import decision

    return await _mutate(
        request,
        user_id=principal.actor,
        key=idempotency_key,
        route="admin.payments.decision",
        body={"approval_id": str(approval_id), "action": action, **body.model_dump(mode="json")},
        admin_principal=principal,
        work=lambda session: decision(
            session,
            approval_id=approval_id,
            kind=body.kind,
            amount=body.amount_paise,
            reason=body.reason,
            actor=principal.actor,
            action=action,
            now=request.app.state.clock.now(),
        ),
    )


@router.post("/admin/payments/operations/{operation_id}/retry")
async def admin_retry(
    operation_id: uuid.UUID,
    body: FinancialRetry,
    request: Request,
    principal: PaymentManage,
    idempotency_key: Key = None,
) -> JSONResponse:
    from app.modules.payments.admin import retry

    return await _mutate(
        request,
        user_id=principal.actor,
        key=idempotency_key,
        route="admin.payments.retry",
        body={"operation_id": str(operation_id), **body.model_dump(mode="json")},
        admin_principal=principal,
        work=lambda session: retry(
            session,
            operation_id=operation_id,
            actor=principal.actor,
            reason=body.reason,
            now=request.app.state.clock.now(),
        ),
    )


@router.get("/me/payments")
async def payment_history(request: Request, current: RestrictedCurrent) -> JSONResponse:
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
