"""AI accounting administration routes (Prompt 19 §5D).

Conventions mirror the attendance adjudication routes: super_admin with
``ai.reconcile`` and recent TOTP at the dependency boundary, reauthorized inside the
mutation transaction, an Idempotency-Key bound to principal, route and request
fingerprint, and a privacy-safe response.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.uow import TransactionSession
from app.modules.admin_auth import repository as admin_repo
from app.modules.admin_auth.permissions import AI_RECONCILE
from app.modules.admin_auth.router import authorized
from app.modules.admin_auth.service import Principal
from app.modules.ai import discrepancy, reconciliation

router = APIRouter(tags=["ai"])

Key = Annotated[str | None, Header(alias="Idempotency-Key")]
ReconcileRecent = Annotated[Principal, Depends(authorized(AI_RECONCILE, recent=True))]


class ReconcileBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["committed", "released"]
    evidence_kind: Literal["PROVIDER_BILLING_RECORD", "PROVEN_NOT_BILLED"]
    evidence_ref: str = Field(min_length=1, max_length=200)
    actual_micro_inr: int | None = Field(default=None, ge=0)
    reason: str = Field(min_length=1, max_length=2000)


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


@router.post("/admin/ai-accounting/reservations/{reservation_id}/reconcile", status_code=200)
async def reconcile_unknown_reservation(
    reservation_id: uuid.UUID,
    body: ReconcileBody,
    request: Request,
    principal: ReconcileRecent,
    idempotency_key: Key = None,
) -> JSONResponse:
    route = "POST /admin/ai-accounting/reservations/{reservation_id}/reconcile"
    payload: dict[str, Any] = body.model_dump(mode="json")
    context = IdempotencyContext(
        key=validate_key(idempotency_key),
        scope=principal.actor,
        route=route,
        request_hash=request_fingerprint(
            scope=principal.actor,
            method=request.method,
            route=route,
            path_params=request.path_params,
            body=payload,
        ),
    )

    async def operation(session: Any) -> EndpointResult:
        from app.modules.admin_auth.router import service as admin_auth_service

        transaction = TransactionSession(session)
        await admin_repo.lock_admin_changes(transaction)
        # Second, in-transaction authorization: a session revoked after the dependency's
        # check, or a TOTP that has gone stale, is refused before any accounting write.
        await admin_auth_service(request).authorize(
            transaction, principal, AI_RECONCILE, recent=True
        )
        result = await reconciliation.reconcile(
            transaction,
            actor=principal.actor,
            reservation_id=reservation_id,
            decision=body.decision,
            evidence_kind=body.evidence_kind,
            evidence_ref=body.evidence_ref,
            actual_micro_inr=body.actual_micro_inr,
            reason=body.reason,
            now=request.app.state.clock.now(),
        )
        return EndpointResult(
            status_code=200,
            body={"reservation_id": str(result["reservation_id"]), "state": result["state"]},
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


class ProposeDiscrepancyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal[
        "VERIFIED_ACTUAL_CHARGE", "VERIFIED_CORRECTED_CHARGE", "VERIFIED_NOT_BILLED", "UNRESOLVED"
    ]
    evidence_kind: Literal["PROVIDER_BILLING_RECORD", "PROVEN_NOT_BILLED"] | None = None
    evidence_ref: str | None = Field(default=None, min_length=1, max_length=200)
    verified_micro_inr: int | None = Field(default=None, ge=0)
    reason: str = Field(min_length=1, max_length=2000)


class DecideDiscrepancyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accept: bool


async def _idempotent_admin_write(
    request: Request,
    principal: Principal,
    idempotency_key: str | None,
    route: str,
    path_params: dict[str, Any],
    payload: dict[str, Any],
    work: Callable[[TransactionSession, dt.datetime], Awaitable[EndpointResult]],
) -> JSONResponse:
    """Shared envelope: idempotent replay, recent TOTP, transaction-time reauthorization."""
    context = IdempotencyContext(
        key=validate_key(idempotency_key),
        scope=principal.actor,
        route=route,
        request_hash=request_fingerprint(
            scope=principal.actor,
            method=request.method,
            route=route,
            path_params=path_params,
            body=payload,
        ),
    )

    async def operation(session: Any) -> EndpointResult:
        from app.modules.admin_auth.router import service as admin_auth_service

        transaction = TransactionSession(session)
        await admin_repo.lock_admin_changes(transaction)
        await admin_auth_service(request).authorize(
            transaction, principal, AI_RECONCILE, recent=True
        )
        result: EndpointResult = await work(transaction, request.app.state.clock.now())
        return result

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


@router.post(
    "/admin/ai-accounting/reservations/{reservation_id}/discrepancy-proposals", status_code=200
)
async def propose_discrepancy_resolution(
    reservation_id: uuid.UUID,
    body: ProposeDiscrepancyBody,
    request: Request,
    principal: ReconcileRecent,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Maker proposal. Pending proposals change no balance."""
    route = "POST /admin/ai-accounting/reservations/{reservation_id}/discrepancy-proposals"
    payload = body.model_dump(mode="json")

    async def work(transaction: TransactionSession, now: Any) -> EndpointResult:
        result = await discrepancy.propose(
            transaction,
            maker=principal.actor,
            reservation_id=reservation_id,
            outcome=body.outcome,
            evidence_kind=body.evidence_kind,
            evidence_ref=body.evidence_ref,
            verified_micro_inr=body.verified_micro_inr,
            reason=body.reason,
            now=now,
        )
        return EndpointResult(status_code=200, body=result)

    return await _idempotent_admin_write(
        request, principal, idempotency_key, route, dict(request.path_params), payload, work
    )


@router.post("/admin/ai-accounting/discrepancy-proposals/{approval_id}/decision", status_code=200)
async def decide_discrepancy_resolution(
    approval_id: uuid.UUID,
    body: DecideDiscrepancyBody,
    request: Request,
    principal: ReconcileRecent,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Independent checker decision. Acceptance executes exactly once or changes nothing."""
    route = "POST /admin/ai-accounting/discrepancy-proposals/{approval_id}/decision"

    async def work(transaction: TransactionSession, now: Any) -> EndpointResult:
        result = await discrepancy.decide(
            transaction,
            checker=principal.actor,
            approval_id=approval_id,
            accept=body.accept,
            now=now,
        )
        return EndpointResult(status_code=200, body=result)

    return await _idempotent_admin_write(
        request,
        principal,
        idempotency_key,
        route,
        dict(request.path_params),
        body.model_dump(mode="json"),
        work,
    )
