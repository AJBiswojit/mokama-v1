"""Authenticated daily-work HTTP boundaries (Part G6, Prompt 15)."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.core.errors import Forbidden, NotFound
from app.core.idempotency import (
    EndpointResult,
    IdempotencyContext,
    request_fingerprint,
    validate_key,
)
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.work import WageProposal
from app.modules.auth.router import Current, RestrictedCurrent
from app.modules.work import hourly_lifecycle, service
from app.modules.work.schemas import (
    ApproveRequest,
    ArriveRequest,
    EarlyFinishRequestCreate,
    HourlyAdditionalWorkRequest,
    HourlyApproveRequest,
    HourlyAttendanceCorrectionCreate,
    HourlyWageProposalCreate,
    MarkAbsentRequest,
    NoShowDecisionRequest,
    ReportNoShowRequest,
    RespondEarlyFinishRequest,
    RespondProposalRequest,
    WageProposalCreate,
)

router = APIRouter(tags=["work"])
Key = Annotated[str | None, Header(alias="Idempotency-Key")]


def _principal(current: Any) -> uuid.UUID:
    user, _session, _roles = current
    return uuid.UUID(str(user.id))


def _require_role(current: Any, role: str) -> None:
    if not any(r.role == role and r.role_status == "active" for r in current[2]):
        raise Forbidden(details={"reason": f"{role}_role_not_active"})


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


def _settings(request: Request) -> Any:
    return request.app.state.settings_service


async def _day_route(
    request: Request,
    current: Any,
    key: Key,
    *,
    work_day_id: uuid.UUID,
    route: str,
    body: dict[str, Any],
    call: Any,
    status_code: int = 200,
) -> JSONResponse:
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=key,
        route=route,
        body={"work_day_id": str(work_day_id), **body},
        status_code=status_code,
        work=lambda session: call(session, user_id),
    )


@router.post("/work-days/{work_day_id}/arrive")
async def arrive(
    work_day_id: uuid.UUID,
    body: ArriveRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "worker")
    return await _day_route(
        request,
        current,
        idempotency_key,
        work_day_id=work_day_id,
        route="work.arrive",
        body=body.model_dump(mode="json"),
        call=lambda session, uid: service.arrive(
            session,
            actor_id=uid,
            work_day_id=work_day_id,
            latitude=body.latitude,
            longitude=body.longitude,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
    )


@router.post("/work-days/{work_day_id}/confirm-arrival")
async def confirm_arrival(
    work_day_id: uuid.UUID,
    body: MarkAbsentRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "employer")
    return await _day_route(
        request,
        current,
        idempotency_key,
        work_day_id=work_day_id,
        route="work.confirm_arrival",
        body={},
        call=lambda session, uid: service.confirm_arrival(
            session,
            actor_id=uid,
            work_day_id=work_day_id,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
    )


@router.post("/work-days/{work_day_id}/finish")
async def finish(
    work_day_id: uuid.UUID,
    body: MarkAbsentRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "worker")
    return await _day_route(
        request,
        current,
        idempotency_key,
        work_day_id=work_day_id,
        route="work.finish",
        body={},
        call=lambda session, uid: service.finish(
            session,
            actor_id=uid,
            work_day_id=work_day_id,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
    )


@router.post("/work-days/{work_day_id}/early-finish-requests", status_code=201)
async def request_early_finish(
    work_day_id: uuid.UUID,
    body: EarlyFinishRequestCreate,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "worker")
    return await _day_route(
        request,
        current,
        idempotency_key,
        work_day_id=work_day_id,
        route="work.early_finish_request",
        body={},
        call=lambda session, uid: service.request_early_finish(
            session,
            actor_id=uid,
            work_day_id=work_day_id,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
        status_code=201,
    )


async def _respond_early_finish(
    request_id: uuid.UUID,
    decision: str,
    request: Request,
    current: Current,
    idempotency_key: Key,
) -> JSONResponse:
    _require_role(current, "employer")
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route=f"work.early_finish_{decision}",
        body={"finish_request_id": str(request_id)},
        work=lambda session: service.respond_early_finish(
            session,
            actor_id=user_id,
            finish_request_id=request_id,
            decision=decision,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
    )


@router.post("/early-finish-requests/{request_id}/accept")
async def accept_early_finish(
    request_id: uuid.UUID,
    body: RespondEarlyFinishRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _respond_early_finish(request_id, "accept", request, current, idempotency_key)


@router.post("/early-finish-requests/{request_id}/reject")
async def reject_early_finish(
    request_id: uuid.UUID,
    body: RespondEarlyFinishRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _respond_early_finish(request_id, "reject", request, current, idempotency_key)


@router.post("/work-days/{work_day_id}/approve")
async def approve(
    work_day_id: uuid.UUID,
    body: ApproveRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "employer")
    return await _day_route(
        request,
        current,
        idempotency_key,
        work_day_id=work_day_id,
        route="work.approve",
        body=body.model_dump(mode="json"),
        call=lambda session, uid: service.approve(
            session,
            actor_id=uid,
            work_day_id=work_day_id,
            bonus_paise=body.bonus_paise,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
    )


@router.post("/work-days/{work_day_id}/mark-absent")
async def mark_absent(
    work_day_id: uuid.UUID,
    body: MarkAbsentRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "employer")
    return await _day_route(
        request,
        current,
        idempotency_key,
        work_day_id=work_day_id,
        route="work.mark_absent",
        body={},
        call=lambda session, uid: service.mark_absent(
            session,
            actor_id=uid,
            work_day_id=work_day_id,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
    )


@router.post("/work-days/{work_day_id}/report-no-show")
async def report_no_show(
    work_day_id: uuid.UUID,
    body: ReportNoShowRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "employer")
    return await _day_route(
        request,
        current,
        idempotency_key,
        work_day_id=work_day_id,
        route="work.report_no_show",
        body={},
        call=lambda session, uid: service.report_no_show(
            session,
            actor_id=uid,
            work_day_id=work_day_id,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
    )


@router.post("/work-days/{work_day_id}/wage-proposals", status_code=201)
async def create_wage_proposal(
    work_day_id: uuid.UUID,
    body: WageProposalCreate,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "employer")
    return await _day_route(
        request,
        current,
        idempotency_key,
        work_day_id=work_day_id,
        route="work.wage_proposal_create",
        body=body.model_dump(mode="json"),
        call=lambda session, uid: service.create_proposal(
            session,
            actor_id=uid,
            work_day_id=work_day_id,
            kind=body.kind,
            amount_paise=body.amount_paise,
            reason=body.reason,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
        status_code=201,
    )


async def _respond_proposal(
    proposal_id: uuid.UUID,
    decision: str,
    request: Request,
    current: Current,
    idempotency_key: Key,
) -> JSONResponse:
    """One proposal namespace for both units (D-13).

    The kind is resolved from the persisted proposal inside the same
    transaction, so a daily proposal can never reach the hourly machine and an
    hourly proposal is never reported as ``not found`` by the daily one.
    """
    user_id = _principal(current)

    async def _dispatch(session: TransactionSession) -> dict[str, Any]:
        owner = (
            await session.execute(
                select(WageProposal.session_id, WageProposal.work_day_id).where(
                    WageProposal.id == proposal_id
                )
            )
        ).one_or_none()
        if owner is None:
            raise NotFound()
        if owner.session_id is not None:
            _require_role(current, "worker")
            return await hourly_lifecycle.respond_wage_proposal(
                session,
                proposal_id=proposal_id,
                actor_id=user_id,
                accept=decision == "accept",
                now=request.app.state.clock.now(),
                settings=_settings(request),
            )
        return await service.respond_proposal(
            session,
            actor_id=user_id,
            proposal_id=proposal_id,
            decision=decision,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        )

    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route=f"work.wage_proposal_{decision}",
        body={"proposal_id": str(proposal_id)},
        work=_dispatch,
    )


@router.post("/wage-proposals/{proposal_id}/accept")
async def accept_wage_proposal(
    proposal_id: uuid.UUID,
    body: RespondProposalRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _respond_proposal(proposal_id, "accept", request, current, idempotency_key)


@router.post("/wage-proposals/{proposal_id}/reject")
async def reject_wage_proposal(
    proposal_id: uuid.UUID,
    body: RespondProposalRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    return await _respond_proposal(proposal_id, "reject", request, current, idempotency_key)


@router.post("/jobs/{job_id}/no-show/decision")
async def no_show_decision(
    job_id: uuid.UUID,
    body: NoShowDecisionRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "employer")
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="work.no_show_decision",
        body={"job_id": str(job_id), **body.model_dump(mode="json")},
        work=lambda session: service.no_show_decision(
            session,
            actor_id=user_id,
            job_id=job_id,
            decision=body.decision,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
    )


@router.get("/work-days/{work_day_id}")
async def get_work_day(
    work_day_id: uuid.UUID,
    request: Request,
    current: RestrictedCurrent,
) -> JSONResponse:
    user_id = _principal(current)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        body = await service.get_work_day(uow.session, actor_id=user_id, work_day_id=work_day_id)
    response = JSONResponse(content=_jsonable(body))
    _private(response)
    return response


@router.get("/sessions/{session_id}")
async def get_hourly_session(
    session_id: uuid.UUID,
    request: Request,
    current: RestrictedCurrent,
) -> JSONResponse:
    user_id = _principal(current)
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        body = await hourly_lifecycle.hourly_session_view(
            uow.session, session_id=session_id, actor_id=user_id
        )
    response = JSONResponse(content=_jsonable(body))
    _private(response)
    return response


@router.post("/sessions/{session_id}/on-the-way")
async def session_on_the_way(
    session_id: uuid.UUID,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "worker")
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="work.hourly_on_the_way",
        body={"session_id": str(session_id)},
        work=lambda session: hourly_lifecycle.on_the_way(
            session,
            session_id=session_id,
            actor_id=user_id,
            now=request.app.state.clock.now(),
        ),
    )


@router.post("/sessions/{session_id}/clock-in")
async def session_clock_in(
    session_id: uuid.UUID,
    body: ArriveRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "worker")
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="work.hourly_clock_in",
        body={"session_id": str(session_id)},
        work=lambda session: hourly_lifecycle.clock_in(
            session,
            session_id=session_id,
            actor_id=user_id,
            now=request.app.state.clock.now(),
            latitude=body.latitude,
            longitude=body.longitude,
        ),
    )


@router.post("/sessions/{session_id}/confirm-clock-in")
async def session_confirm_clock_in(
    session_id: uuid.UUID,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "employer")
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="work.hourly_confirm_clock_in",
        body={"session_id": str(session_id)},
        work=lambda session: hourly_lifecycle.confirm_clock_in(
            session,
            session_id=session_id,
            actor_id=user_id,
            actor_type="employer",
            now=request.app.state.clock.now(),
        ),
    )


@router.post("/sessions/{session_id}/clock-out")
async def session_clock_out(
    session_id: uuid.UUID,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "worker")
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="work.hourly_clock_out",
        body={"session_id": str(session_id)},
        work=lambda session: hourly_lifecycle.clock_out(
            session,
            session_id=session_id,
            actor_id=user_id,
            now=request.app.state.clock.now(),
            settings=_settings(request),
        ),
    )


@router.post("/sessions/{session_id}/approve")
async def session_approve(
    session_id: uuid.UUID,
    body: HourlyApproveRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "employer")
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="work.hourly_approve",
        body={"session_id": str(session_id), **body.model_dump(mode="json")},
        work=lambda session: hourly_lifecycle.approve(
            session,
            session_id=session_id,
            actor_id=user_id,
            actor_type="employer",
            now=request.app.state.clock.now(),
            approved_minutes=body.approved_minutes,
            approved_additional_minutes=body.approved_additional_minutes,
            bonus_paise=body.bonus_paise,
            settings=_settings(request),
        ),
    )


@router.post("/sessions/{session_id}/wage-proposals")
async def session_create_wage_proposal(
    session_id: uuid.UUID,
    body: HourlyWageProposalCreate,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    _require_role(current, "employer")
    user_id = _principal(current)
    now = request.app.state.clock.now()
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="work.hourly_wage_proposal_create",
        body={"session_id": str(session_id), **body.model_dump(mode="json")},
        status_code=201,
        work=lambda session: hourly_lifecycle.propose_wage_adjustment(
            session,
            session_id=session_id,
            actor_id=user_id,
            kind=body.kind,
            proposed_minutes=body.proposed_minutes,
            amount_paise=body.amount_paise,
            reason=body.reason,
            now=now,
            settings=_settings(request),
        ),
    )


@router.post("/sessions/{session_id}/additional-work")
async def session_authorize_additional_work(
    session_id: uuid.UUID,
    body: HourlyAdditionalWorkRequest,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Employer authorizes extra minutes for one session occurrence (O6).

    The authorization is durable and occurrence-specific; its funding tranche
    identity is ``topup:overage:{session_id}:{authorization_id}``.
    """
    _require_role(current, "employer")
    user_id = _principal(current)
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="work.hourly_authorize_additional",
        body={"session_id": str(session_id), **body.model_dump(mode="json")},
        status_code=201,
        work=lambda session: hourly_lifecycle.authorize_additional_work(
            session,
            session_id=session_id,
            actor_id=user_id,
            authorized_minutes=body.authorized_minutes,
            reason=body.reason,
            now=request.app.state.clock.now(),
        ),
    )


@router.post("/sessions/{session_id}/attendance-corrections", status_code=201)
async def session_report_attendance_correction(
    session_id: uuid.UUID,
    body: HourlyAttendanceCorrectionCreate,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Worker reports a clock-time correction for support review (O4A).

    The authoritative timestamp is never rewritten by this route; the report
    is append-only evidence and adjudication belongs to Prompt 17.
    """
    _require_role(current, "worker")
    user_id = _principal(current)
    evidence: dict[str, Any] = {"reason_code": "attendance_correction_reported"}
    return await _mutate(
        request,
        user_id=user_id,
        key=idempotency_key,
        route="work.hourly_attendance_correction",
        body={"session_id": str(session_id), **body.model_dump(mode="json")},
        status_code=201,
        work=lambda session: hourly_lifecycle.report_attendance_correction(
            session,
            session_id=session_id,
            actor_id=user_id,
            kind=body.kind,
            reported_event_at=body.reported_event_at,
            evidence=evidence,
            now=request.app.state.clock.now(),
        ),
    )


__all__ = ["router"]
