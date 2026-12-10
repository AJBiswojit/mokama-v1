"""Liveness and readiness endpoints (PROMPT 00 item 7, extended by PROMPT 09).

Two deliberately different signals, per Part M8:

``GET /healthz``
    *Process* liveness. It answers 200 whenever the event loop can serve a
    request - even when PostgreSQL and Redis are both down - because restarting
    a healthy process does not fix a dead database.

``GET /readyz``
    *Dependency* readiness. It probes PostgreSQL and Redis for real, under
    bounded timeouts, and returns 503 if either required dependency is
    unavailable. Since Prompt 09 the scheduler heartbeat is a required
    readiness condition (binding Part E11 step 7): readiness fails when the
    heartbeat is missing or older than 60 seconds. A failed readiness never
    kills the API process; it exposes the degraded state and lets operators
    route work accordingly.

The heartbeat represents actual scheduler-loop operation (it is written only
after a real tick), so a bare heartbeat task cannot hide a dead scheduler.
Liveness stays 200 during a scheduler outage; readiness turns red. Public
health payloads carry only bounded, safe diagnostics: never action payloads,
business identifiers or credentials.
"""

from __future__ import annotations

import datetime as dt
import enum
import json
from typing import Any, Final

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, Field

from app.core.config import Settings
from app.core.db import DependencyCheck, DependencyStatus, check_database
from app.core.redis import check_redis
from app.core.request_context import current_request_id
from app.workers.scheduler_loop import PLANNED_HEARTBEAT_KEY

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


#: Background components without a binding heartbeat contract. The scheduler
#: moved into the required readiness checks when Prompt 09 shipped its engine.
BACKGROUND_COMPONENTS: Final[dict[str, str]] = {
    "worker": "Prompt 07 ARQ notification worker exists; API has no worker heartbeat",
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


async def _scheduler_report(request: Request, settings: Settings, clock: Any) -> ComponentReport:
    """Evaluate the scheduler heartbeat (safe, bounded diagnostics only)."""
    try:
        raw = await request.app.state.redis.get(PLANNED_HEARTBEAT_KEY)
    except Exception:
        return ComponentReport(
            status=ComponentState.UNAVAILABLE,
            detail="scheduler heartbeat unreadable",
            required=True,
        )
    if raw is None:
        return ComponentReport(
            status=ComponentState.UNAVAILABLE,
            detail="scheduler heartbeat missing",
            required=True,
        )
    try:
        payload: dict[str, Any] = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        tick_at = dt.datetime.fromisoformat(str(payload["tick_at"]))
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return ComponentReport(
            status=ComponentState.UNAVAILABLE,
            detail="scheduler heartbeat invalid",
            required=True,
        )
    age = (clock.now() - tick_at).total_seconds()
    if age > settings.scheduler_heartbeat_max_age_seconds:
        return ComponentReport(
            status=ComponentState.UNAVAILABLE,
            detail="scheduler heartbeat stale",
            required=True,
        )
    lag = payload.get("lag_seconds")
    detail = "scheduler heartbeat healthy"
    if isinstance(lag, (int, float)):
        detail = f"scheduler heartbeat healthy; lag {lag:.0f}s"
    return ComponentReport(status=ComponentState.OK, detail=detail, required=True)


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
    summary="Dependency and scheduler readiness",
    description=(
        "Probes PostgreSQL and Redis under bounded timeouts and checks the "
        "scheduler heartbeat contract. Returns 503 when any required check is "
        "unavailable. Background components are reported as not_implemented "
        "and never as healthy."
    ),
    responses={503: {"model": ReadinessResponse, "description": "A required check is down"}},
)
async def readyz(request: Request, response: Response) -> ReadinessResponse:
    settings: Settings = request.app.state.settings
    database_check = await check_database(request.app.state.engine, settings)
    redis_check = await check_redis(request.app.state.redis, settings)
    scheduler_check = await _scheduler_report(request, settings, request.app.state.clock)

    checks = {
        "database": _to_report(database_check),
        "redis": _to_report(redis_check),
        "scheduler": scheduler_check,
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
            "background components without a heartbeat contract are reported as "
            "not_implemented and excluded from the readiness decision",
            "scheduler readiness follows the Prompt 09 heartbeat contract: "
            "missing or stale heartbeat fails readiness without killing the API",
        ],
    )
    response.status_code = (
        status.HTTP_200_OK if required_ok else status.HTTP_503_SERVICE_UNAVAILABLE
    )
    return body
