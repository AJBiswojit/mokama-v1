"""Pending lost-phone recovery evidence: no account login or review decision."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.ratelimit import DEFAULT_POLICIES, client_ip
from app.modules.auth.router import _phone_service
from app.modules.users.router import Files

router = APIRouter(prefix="/auth/phone-recovery", tags=["pending recovery"])
Capability = Annotated[str, Header(alias="X-Recovery-Capability")]


class RecoveryIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_type: str
    size_bytes: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RecoveryExplanation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    explanation: str = Field(min_length=10, max_length=500)


class RecoveryDoc(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: uuid.UUID
    doc_type: str


async def limited(request: Request) -> None:
    await request.app.state.rate_limiter.enforce(
        DEFAULT_POLICIES["otp_verify"], "ip:" + client_ip(request)
    )


@router.get("/{request_id}/status")
async def status(
    request_id: uuid.UUID, capability: Capability, request: Request, response: Response
) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    await limited(request)
    scope = await _phone_service(request).recovery_request(request_id, capability)
    return {"status": "pending_review", "expires_at": scope["expires_at"].isoformat()}


@router.post("/{request_id}/files/presign")
async def recovery_intent(
    request_id: uuid.UUID,
    capability: Capability,
    body: RecoveryIntent,
    request: Request,
    files: Files,
) -> dict[str, str]:
    await limited(request)
    scope = await _phone_service(request).recovery_request(request_id, capability)
    return await files.intent(
        scope["user_id"],
        "recovery_evidence",
        body.content_type,
        body.size_bytes,
        body.sha256,
        request_id,
    )


@router.post("/{request_id}/files/{file_id}/complete")
async def recovery_complete(
    request_id: uuid.UUID,
    file_id: uuid.UUID,
    capability: Capability,
    request: Request,
    files: Files,
) -> dict[str, str]:
    await limited(request)
    scope = await _phone_service(request).recovery_request(request_id, capability)
    # A capability is not ordinary /me access. This path is scoped to files
    # created for recovery evidence only; the underlying service checks ownership.
    return await files.complete(
        scope["user_id"], file_id, purpose="recovery_evidence", recovery_request_id=request_id
    )


@router.post("/{request_id}/explanation", status_code=204)
async def explanation(
    request_id: uuid.UUID, capability: Capability, body: RecoveryExplanation, request: Request
) -> None:
    await limited(request)
    await _phone_service(request).explain_recovery(request_id, capability, body.explanation)


@router.post("/{request_id}/evidence")
async def attach(
    request_id: uuid.UUID, capability: Capability, body: RecoveryDoc, request: Request
) -> dict[str, str]:
    await limited(request)
    return await _phone_service(request).attach_recovery_evidence(
        request_id, capability, body.file_id, body.doc_type
    )
