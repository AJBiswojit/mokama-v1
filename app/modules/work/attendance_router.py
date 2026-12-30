"""HTTP surface for attendance adjudication (D-16-O, owner-approved design).

Conventions mirror the dispute decision routes:

* Mutations require ``disputes.manage`` with recent TOTP at the dependency boundary and
  again inside the mutation transaction (``authorize(..., recent=True)``), so a session
  revoked or left stale between the two checks is refused before any write.
* Every mutation runs under the Idempotency-Key contract, keyed to the principal, route
  and a request fingerprint.
* Responses are privacy-safe projections: evidence references, raw evidence and free-text
  reasons are never returned, only opaque identifiers, determinations, digests and states.
* Maker and checker identities are enforced by the service; the checker must be an active
  super-admin who is neither a party nor a linked account.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.core.errors import NotFound
from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.identity import AdminActionApproval
from app.db.models.work import HourlyAttendanceFinding
from app.modules.admin_auth import repository as admin_repo
from app.modules.admin_auth.permissions import DISPUTES
from app.modules.admin_auth.router import authorized
from app.modules.admin_auth.service import Principal
from app.modules.work import attendance

router = APIRouter(tags=["attendance"])

Key = Annotated[str | None, Header(alias="Idempotency-Key")]
ManageRecent = Annotated[Principal, Depends(authorized(DISPUTES, recent=True))]
# Attendance adjudication reads are reviewer-level: support holds only the masked dispute read.
ReadPrincipal = Annotated[Principal, Depends(authorized(DISPUTES))]


class ProposeFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    determination: Literal["QUALIFYING_ARRIVAL", "NOT_ESTABLISHED"]
    qualifying_arrival_at: dt.datetime | None = None
    evidence_refs: list[str] = Field(min_length=1, max_length=20)
    reason: str = Field(min_length=1, max_length=2000)
    dispute_id: uuid.UUID | None = None


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _settings(request: Request) -> Any:
    return request.app.state.settings_service


def _now(request: Request) -> dt.datetime:
    result: dt.datetime = request.app.state.clock.now()
    return result


async def _mutate(
    request: Request,
    *,
    principal: Principal,
    key: str | None,
    route: str,
    body: dict[str, Any],
    work: Any,
) -> JSONResponse:
    """Idempotent, re-authorized mutation: the same guard as the dispute decision routes."""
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
        from app.modules.admin_auth.router import service as admin_auth_service

        await admin_repo.lock_admin_changes(transaction)
        # Second, in-transaction authorization: a session revoked after the dependency's
        # check, or a TOTP that has gone stale, is refused before any finding is written.
        await admin_auth_service(request).authorize(transaction, principal, DISPUTES, recent=True)
        return EndpointResult(status_code=200, body=await work(transaction))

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


def _approval_view(row: AdminActionApproval) -> dict[str, Any]:
    """Pending or decided proposal: no evidence references, no free-text reason."""
    payload = row.approved_payload or {}
    return {
        "approval_id": str(row.id),
        "session_id": str(row.target_id),
        "state": row.state,
        "determination": payload.get("determination"),
        "evidence_digest": payload.get("evidence_digest"),
        "expires_at": row.expires_at.isoformat(),
        "maker_admin_id": str(row.maker_admin_id),
        "checker_admin_id": str(row.checker_admin_id) if row.checker_admin_id else None,
    }


def _finding_view(row: HourlyAttendanceFinding) -> dict[str, Any]:
    return {
        "finding_id": str(row.id),
        "session_id": str(row.session_id),
        "assignment_id": str(row.assignment_id),
        "determination": row.determination,
        "qualifying_arrival_at": (
            row.qualifying_arrival_at.isoformat() if row.qualifying_arrival_at else None
        ),
        "money_effect": row.money_effect,
        "evidence_digest": row.evidence_digest,
        "maker_admin_id": str(row.maker_admin_id),
        "checker_admin_id": str(row.checker_admin_id),
        "decided_at": row.decided_at.isoformat(),
        "executed_at": row.executed_at.isoformat(),
    }


@router.post("/admin/hourly-sessions/{session_id}/attendance-findings", status_code=200)
async def propose_attendance_finding(
    session_id: uuid.UUID,
    body: ProposeFinding,
    request: Request,
    principal: ManageRecent,
    idempotency_key: Key = None,
) -> JSONResponse:
    async def work(session: TransactionSession) -> dict[str, Any]:
        result = await attendance.propose_finding(
            session,
            actor=principal.actor,
            session_id=session_id,
            determination=body.determination,
            qualifying_arrival_at=body.qualifying_arrival_at,
            evidence_refs=body.evidence_refs,
            reason=body.reason,
            dispute_id=body.dispute_id,
            now=_now(request),
        )
        return {k: v for k, v in result.items() if k in _PROPOSAL_KEYS}

    return await _mutate(
        request,
        principal=principal,
        key=idempotency_key,
        route="admin.attendance.propose",
        body=body.model_dump(mode="json"),
        work=work,
    )


_PROPOSAL_KEYS = {"approval_id", "session_id", "determination", "expires_at", "state"}


async def _decide(
    request: Request,
    *,
    principal: Principal,
    key: str | None,
    approval_id: uuid.UUID,
    accept: bool,
) -> JSONResponse:
    async def work(session: TransactionSession) -> dict[str, Any]:
        result = await attendance.decide_finding(
            session,
            actor=principal.actor,
            approval_id=approval_id,
            accept=accept,
            now=_now(request),
        )
        return {k: v for k, v in result.items() if k in _DECISION_KEYS}

    return await _mutate(
        request,
        principal=principal,
        key=key,
        route="admin.attendance.approve" if accept else "admin.attendance.reject",
        body={"approval_id": str(approval_id), "accept": accept},
        work=work,
    )


_DECISION_KEYS = {"approval_id", "finding_id", "state", "money_effect"}


@router.post("/admin/attendance-findings/{approval_id}/approve", status_code=200)
async def approve_attendance_finding(
    approval_id: uuid.UUID,
    body: DecisionBody,
    request: Request,
    principal: ManageRecent,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _decide(
        request,
        principal=principal,
        key=idempotency_key,
        approval_id=approval_id,
        accept=True,
    )


@router.post("/admin/attendance-findings/{approval_id}/reject", status_code=200)
async def reject_attendance_finding(
    approval_id: uuid.UUID,
    body: DecisionBody,
    request: Request,
    principal: ManageRecent,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _decide(
        request,
        principal=principal,
        key=idempotency_key,
        approval_id=approval_id,
        accept=False,
    )


@router.get("/admin/hourly-sessions/{session_id}/attendance-findings")
async def list_attendance_findings(
    session_id: uuid.UUID,
    request: Request,
    principal: ReadPrincipal,
) -> JSONResponse:
    """Read-only: effective findings and proposals for one session (no evidence refs)."""
    from app.db.models.work import HourlySession

    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        if await uow.session.raw.get(HourlySession, session_id) is None:
            raise NotFound()
        findings = (
            (
                await uow.session.raw.execute(
                    select(HourlyAttendanceFinding)
                    .where(HourlyAttendanceFinding.session_id == session_id)
                    .order_by(HourlyAttendanceFinding.decided_at)
                )
            )
            .scalars()
            .all()
        )
        proposals = (
            (
                await uow.session.raw.execute(
                    select(AdminActionApproval)
                    .where(
                        AdminActionApproval.operation_type == attendance.OPERATION,
                        AdminActionApproval.target_id == session_id,
                    )
                    .order_by(AdminActionApproval.expires_at)
                )
            )
            .scalars()
            .all()
        )
    response = JSONResponse(
        content={
            "findings": [_finding_view(row) for row in findings],
            "proposals": [_approval_view(row) for row in proposals],
        }
    )
    _private(response)
    return response
