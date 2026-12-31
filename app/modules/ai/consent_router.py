"""Authenticated AI consent routes (Prompt 19 consent batch).

Routes: ``GET /ai/consents``, ``POST /ai/consents`` (grant), ``POST /ai/consents/withdraw``.

* Ordinary ``Current`` authentication. Restricted (suspended-account) sessions are refused,
  because the restricted path exposes only the dispute and wage routes. Consent for AI is therefore
  never granted or withdrawn from a restricted session.
* Only the caller's own consent is read or changed. There is no account identifier in any request.
* Mutations are idempotent by their state, and the response is the same for a repeat.
* Refusals use the standard error envelope. ``CONSENT_REQUIRED`` never says which condition failed.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.security import hmac_sha256
from app.modules.ai import consent
from app.modules.auth.router import Current

router = APIRouter(tags=["ai"])


class AIConsentBody(BaseModel):
    """A grant names the purpose, the presented language and the notice version it displayed.

    The server selects the notice text and computes its digest. The body cannot supply either.
    """

    model_config = ConfigDict(extra="forbid")

    purpose: Literal["ai_processing", "voice_processing", "ai_evaluation_retention"]
    language: Literal["en", "hi", "or"]
    version: str = Field(min_length=1, max_length=64)


class AIConsentWithdrawBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: Literal["ai_processing", "voice_processing", "ai_evaluation_retention"]


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _meta(request: Request) -> tuple[str, str | None]:
    settings = request.app.state.settings
    address = request.client.host if request.client else "unknown"
    ip_hash = hmac_sha256(settings.otp_hmac_secret.get_secret_value(), address)
    agent = request.headers.get("user-agent")
    return ip_hash, (agent[:255] if agent else None)


@router.get("/ai/consents")
async def read_consents(
    request: Request,
    current: Current,
    response: Response,
    language: Literal["en", "hi", "or"] = "en",
) -> list[dict[str, Any]]:
    """The caller's own consent state and the applicable notice in the requested language."""
    _no_store(response)
    user, _session_row, _roles = current
    return await consent.status(
        request.app.state.sessionmaker,
        user.id,
        language=language,
        production=request.app.state.settings.is_production,
    )


@router.post("/ai/consents", status_code=200)
async def grant_consent(
    body: AIConsentBody,
    request: Request,
    current: Current,
    response: Response,
) -> dict[str, Any]:
    _no_store(response)
    user, _session_row, _roles = current
    ip_hash, agent = _meta(request)
    return await consent.grant(
        request.app.state.sessionmaker,
        request.app.state.clock,
        production=request.app.state.settings.is_production,
        account=user.id,
        purpose=body.purpose,
        language=body.language,
        version=body.version,
        ip_hash=ip_hash,
        agent=agent,
    )


@router.post("/ai/consents/withdraw", status_code=200)
async def withdraw_consent(
    body: AIConsentWithdrawBody,
    request: Request,
    current: Current,
    response: Response,
) -> dict[str, Any]:
    _no_store(response)
    user, _session_row, _roles = current
    ip_hash, agent = _meta(request)
    return await consent.withdraw(
        request.app.state.sessionmaker,
        request.app.state.clock,
        account=user.id,
        purpose=body.purpose,
        ip_hash=ip_hash,
        agent=agent,
    )


__all__ = ["router"]
