"""Liveness and readiness endpoints (PROMPT 00 item 7).

Two deliberately different signals, per Part M8:

``GET /healthz``
    *Process* liveness. It answers 200 whenever the event loop can serve a
    request - even when PostgreSQL and Redis are both down - because restarting
    a healthy process does not fix a dead database.

``GET /readyz``
    *Dependency* readiness. It probes PostgreSQL and Redis for real, under
    bounded timeouts, and returns 503 if either required dependency is
    unavailable.

Neither endpoint fabricates background-processing health. The ARQ notification
worker and outbox publisher are implemented in Prompt 07, but the API has no
worker heartbeat and cannot claim their process is running. Those health signals
remain ``NOT_IMPLEMENTED`` and out of the readiness decision. Prompt 09 owns
the future scheduler and heartbeat contract.
"""

from __future__ import annotations

import enum
from typing import Final

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, Field

from app.core.config import Settings
from app.core.db import DependencyCheck, DependencyStatus, check_database
from app.core.redis import check_redis
from app.core.request_context import current_request_id

router = APIRouter(tags=["health"])

API_VERSION: Final[str] = "0.1.0"
REQUEST_ID_HEADER: Final[str] = "X-Request-ID"


class ComponentState(enum.StrEnum):
    OK = "ok"
    UNAVAILABLE = "unavailable"
    #: Code exists as a placeholder but does nothing yet - never reported as ok.
    NOT_IMPLEMENTED = "not_implemented"
    #: Feature exists but the operator has not enabled it.
    NOT_CONFIGURED = "not_configured"


class ComponentReport(BaseModel):
    """One line of the readiness report."""

    status: ComponentState
    detail: str = ""
    required: bool = True
    latency_ms: float | None = None


class LivenessResponse(BaseModel):
    status: str = "ok"
    service: str
    version: str
    app_env: str
    request_id: str = ""


class ReadinessResponse(BaseModel):
    status: str = Field(description="ok when every required dependency is ready, else degraded")
    service: str
    version: str
    app_env: str
    request_id: str = ""
    checks: dict[str, ComponentReport]
    background: dict[str, ComponentReport]
    notes: list[str] = Field(default_factory=list)


#: Background components and what they actually are in Prompt 00. Kept in one
#: place so tests can assert nothing claims to be healthy before it exists.
BACKGROUND_COMPONENTS: Final[dict[str, str]] = {
    "worker": "Prompt 07 ARQ notification worker exists; API has no worker heartbeat",
    "scheduler": "scheduler loop placeholder; no deadline engine exists (Prompt 09)",
    "outbox_publisher": "Prompt 07 outbox publisher exists; API has no worker heartbeat",
}


def _to_report(check: DependencyCheck) -> ComponentReport:
    state = ComponentState.OK if check.status is DependencyStatus.OK else ComponentState.UNAVAILABLE
    return ComponentReport(
        status=state,
        detail=check.detail,
        required=True,
        latency_ms=check.latency_ms,
    )


def _background_report() -> dict[str, ComponentReport]:
    return {
        name: ComponentReport(status=ComponentState.NOT_IMPLEMENTED, detail=detail, required=False)
        for name, detail in BACKGROUND_COMPONENTS.items()
    }


def _request_id(request: Request) -> str:
    return current_request_id() or request.headers.get(REQUEST_ID_HEADER, "")


@router.get(
    "/healthz",
    response_model=LivenessResponse,
    summary="Process liveness",
    description=(
        "Returns 200 whenever the process can serve HTTP. Does not touch "
        "PostgreSQL or Redis, and does not imply readiness."
    ),
)
async def healthz(request: Request) -> LivenessResponse:
    settings: Settings = request.app.state.settings
    return LivenessResponse(
        status="ok",
        service=settings.app_name,
        version=API_VERSION,
        app_env=settings.app_env.value,
        request_id=_request_id(request),
    )


@router.get(
    "/readyz",
    response_model=ReadinessResponse,
    summary="Dependency readiness",
    description=(
        "Probes PostgreSQL and Redis under bounded timeouts. Returns 503 when "
        "any required dependency is unavailable. Background components are "
        "reported as not_implemented and never as healthy."
    ),
    responses={503: {"model": ReadinessResponse, "description": "A required dependency is down"}},
)
async def readyz(request: Request, response: Response) -> ReadinessResponse:
    settings: Settings = request.app.state.settings
    database_check = await check_database(request.app.state.engine, settings)
    redis_check = await check_redis(request.app.state.redis, settings)

    checks = {
        "database": _to_report(database_check),
        "redis": _to_report(redis_check),
    }
    required_ok = all(report.status is ComponentState.OK for report in checks.values())
    body = ReadinessResponse(
        status="ok" if required_ok else "degraded",
        service=settings.app_name,
        version=API_VERSION,
        app_env=settings.app_env.value,
        request_id=_request_id(request),
        checks=checks,
        background=_background_report(),
        notes=[
            "background components are reported as not_implemented placeholders in "
            "Prompt 00 and are deliberately excluded from the readiness decision",
            "scheduler heartbeat check is added in Prompt 09",
        ],
    )
    response.status_code = (
        status.HTTP_200_OK if required_ok else status.HTTP_503_SERVICE_UNAVAILABLE
    )
    return body
