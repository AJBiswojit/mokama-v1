"""Administrator authentication HTTP boundary; no marketplace principal accepted."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.core.errors import Unauthorized
from app.core.ratelimit import RateLimitPolicy, client_ip
from app.core.security import hmac_sha256
from app.core.uow import UnitOfWork
from app.modules.admin_auth.service import AdminAuth, Principal

router = APIRouter(prefix="/admin/auth", tags=["admin authentication"])
bearer = HTTPBearer(auto_error=False, scheme_name="AdminBearer")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Strict):
    email: str = Field(min_length=3, max_length=255)
    password: SecretStr = Field(min_length=1, max_length=256)


class Challenge(Strict):
    challenge_id: SecretStr = Field(min_length=1, max_length=100)


class Factor(Challenge):
    code: SecretStr = Field(min_length=1, max_length=64)
    backup: bool = False


class Enrollment(Challenge):
    code: SecretStr = Field(min_length=1, max_length=64)
    new_password: SecretStr | None = Field(default=None, max_length=256)


class Refresh(Strict):
    refresh_token: SecretStr = Field(min_length=1, max_length=128)


class Password(Strict):
    new_password: SecretStr = Field(min_length=1, max_length=256)


class Reauth(Strict):
    password: SecretStr = Field(min_length=1, max_length=256)
    code: SecretStr = Field(min_length=1, max_length=64)


def service(request: Request) -> AdminAuth:
    return AdminAuth(
        request.app.state.sessionmaker,
        request.app.state.settings,
        request.app.state.clock,
        request.app.state.admin_hash_slots,
    )


Service = Annotated[AdminAuth, Depends(service)]


def authorized(
    permission: str = "security.self", *, recent: bool = False
) -> Callable[..., Awaitable[Principal]]:
    async def dependency(
        svc: Service, auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
    ) -> Principal:
        if auth is None:
            raise Unauthorized()
        principal = svc.parse(auth.credentials)
        async with UnitOfWork(svc.sessions) as uow:
            await svc.authorize(uow.session, principal, permission, recent=recent)
        return principal

    return dependency


Current = Annotated[Principal, Depends(authorized())]


async def throttle(request: Request, name: str, scope: str | None = None) -> None:
    settings = request.app.state.settings
    if not settings.rate_limit_enabled and settings.is_production:
        from app.core.errors import ServiceUnavailable

        raise ServiceUnavailable()
    limiter = request.app.state.rate_limiter
    await limiter.enforce(
        RateLimitPolicy(name=f"admin_{name}_ip", limit=20, window_seconds=300), client_ip(request)
    )
    if scope is not None:
        digest = hmac_sha256(settings.app_secret.get_secret_value(), scope)
        await limiter.enforce(
            RateLimitPolicy(name=f"admin_{name}_scope", limit=12, window_seconds=300), digest
        )


@router.post("/login")
async def login(body: Login, request: Request, svc: Service) -> dict[str, str | int]:
    email = body.email.strip().casefold()
    await throttle(request, "login", email)
    return await svc.login(email, body.password.get_secret_value())


@router.post("/2fa/setup")
async def setup(body: Challenge, request: Request, svc: Service) -> dict[str, str | int]:
    challenge = body.challenge_id.get_secret_value()
    await throttle(request, "setup", challenge)
    return await svc.setup(challenge)


@router.post("/2fa/confirm")
async def confirm(body: Enrollment, request: Request, svc: Service) -> dict[str, object]:
    challenge = body.challenge_id.get_secret_value()
    await throttle(request, "factor", challenge)
    return await svc.verify_factor(
        challenge,
        body.code.get_secret_value(),
        enroll=True,
        password=body.new_password.get_secret_value() if body.new_password else None,
    )


@router.post("/2fa")
async def second_factor(body: Factor, request: Request, svc: Service) -> dict[str, object]:
    challenge = body.challenge_id.get_secret_value()
    await throttle(request, "factor", challenge)
    return await svc.verify_factor(challenge, body.code.get_secret_value(), backup=body.backup)


@router.post("/refresh")
async def refresh(body: Refresh, request: Request, svc: Service) -> dict[str, str | int]:
    token = body.refresh_token.get_secret_value()
    await throttle(request, "refresh", token)
    return await svc.refresh(token)


@router.get("/sessions")
async def sessions(svc: Service, principal: Current) -> dict[str, list[dict[str, str]]]:
    return {"items": await svc.sessions_for(principal)}


@router.delete("/sessions/{sid}", status_code=204)
async def revoke(sid: uuid.UUID, svc: Service, principal: Current) -> Response:
    await svc.logout(principal, target=sid)
    return Response(status_code=204)


@router.post("/logout", status_code=204)
async def logout(svc: Service, principal: Current) -> Response:
    await svc.logout(principal)
    return Response(status_code=204)


@router.post("/logout-all", status_code=204)
async def logout_all(svc: Service, principal: Current) -> Response:
    await svc.logout(principal, all_sessions=True)
    return Response(status_code=204)


@router.post("/reauth", status_code=204)
async def reauth(body: Reauth, request: Request, svc: Service, principal: Current) -> Response:
    await throttle(request, "reauth", str(principal.actor))
    await svc.reauth(principal, body.password.get_secret_value(), body.code.get_secret_value())
    return Response(status_code=204)


@router.post("/password/change", status_code=204)
async def change_password(
    body: Password, request: Request, svc: Service, principal: Current
) -> Response:
    await throttle(request, "password_change", str(principal.actor))
    await svc.change_password(principal, body.new_password.get_secret_value())
    return Response(status_code=204)
