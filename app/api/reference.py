"""Public reference endpoints under ``/api/v1/ref`` (Part G3, Prompt 03, D6).

Every route is public, rate limited with the ``public_read`` policy, and answers
with ``ETag``, ``Cache-Control`` and ``Vary: Accept-Language``. A matching
``If-None-Match`` returns a bodyless 304.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any, Final

from fastapi import APIRouter, Depends, Request, Response

from app.core.deps import UnitOfWorkDep
from app.core.i18n import parse_accept_language
from app.core.ratelimit import rate_limit
from app.modules.reference import service
from app.modules.reference.settings_service import SettingsService

router = APIRouter(
    prefix="/ref",
    tags=["reference"],
    dependencies=[Depends(rate_limit("public_read"))],
)

_VARY: Final[str] = "Accept-Language"


def get_settings_service(request: Request) -> SettingsService:
    service_instance: SettingsService = request.app.state.settings_service
    return service_instance


SettingsServiceDep = Depends(get_settings_service)


def canonical_json(body: dict[str, Any]) -> bytes:
    """The exact bytes that are hashed for the ETag and sent to the client."""
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def make_etag(payload: bytes) -> str:
    return '"' + hashlib.sha256(payload).hexdigest() + '"'


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 weak comparison: ``*`` matches anything; ``W/`` is ignored."""
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    return any(
        candidate.strip().removeprefix("W/") == etag for candidate in if_none_match.split(",")
    )


def _respond(
    request: Request, injected: Response, body: dict[str, Any], *, max_age: int
) -> Response:
    payload = canonical_json(body)
    etag = make_etag(payload)
    headers: dict[str, str] = {
        "ETag": etag,
        "Cache-Control": f"public, max-age={max_age}",
        "Vary": _VARY,
    }
    # Rate-limit headers were set on the injected response by the dependency.
    # A returned Response does not inherit them, so copy them across.
    for name, value in injected.headers.items():
        if name.lower() not in {"content-length", "content-type"}:
            headers.setdefault(name, value)
    if etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return Response(content=payload, media_type="application/json", headers=headers)


def _language(request: Request) -> str:
    return parse_accept_language(request.headers.get("accept-language"))


@router.get("/states", summary="Active states, in stable order")
async def states(request: Request, response: Response, uow: UnitOfWorkDep) -> Response:
    body = await service.list_states(uow.session, _language(request))
    return _respond(request, response, body, max_age=service.LIST_MAX_AGE_SECONDS)


@router.get("/districts", summary="Active districts of one active state")
async def districts(
    request: Request,
    response: Response,
    uow: UnitOfWorkDep,
    state_id: uuid.UUID,
) -> Response:
    body = await service.list_districts(uow.session, state_id, _language(request))
    return _respond(request, response, body, max_age=service.LIST_MAX_AGE_SECONDS)


@router.get("/blocks", summary="Active blocks of one active district")
async def blocks(
    request: Request,
    response: Response,
    uow: UnitOfWorkDep,
    district_id: uuid.UUID,
) -> Response:
    body = await service.list_blocks(uow.session, district_id, _language(request))
    return _respond(request, response, body, max_age=service.LIST_MAX_AGE_SECONDS)


@router.get("/trades", summary="Active trades")
async def trades(request: Request, response: Response, uow: UnitOfWorkDep) -> Response:
    body = await service.list_trades(uow.session, _language(request))
    return _respond(request, response, body, max_age=service.LIST_MAX_AGE_SECONDS)


@router.get("/employer-categories", summary="Active employer categories")
async def employer_categories(request: Request, response: Response, uow: UnitOfWorkDep) -> Response:
    body = await service.list_employer_categories(uow.session, _language(request))
    return _respond(request, response, body, max_age=service.LIST_MAX_AGE_SECONDS)


@router.get("/config", summary="Public timers and limits (allowlisted keys only)")
async def config(
    request: Request,
    response: Response,
    settings_service: SettingsService = SettingsServiceDep,
) -> Response:
    body = await service.public_config(settings_service)
    return _respond(request, response, body, max_age=service.CONFIG_MAX_AGE_SECONDS)


__all__ = ["canonical_json", "etag_matches", "make_etag", "router"]
