"""File-intent endpoints; signed local transfer is available only in dev/test."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import Response as RawResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.errors import ValidationFailed
from app.modules.auth.router import Current, RestrictedCurrent
from app.modules.users.router import Files

router = APIRouter(tags=["private files"])


class FileIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purpose: Literal["profile_photo", "id_document", "labour_card", "gst_doc", "dispute_evidence"]
    content_type: Literal["image/jpeg", "image/png", "image/webp", "application/pdf"]
    size_bytes: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/me/files/presign")
async def presign(
    body: FileIntent, principal: RestrictedCurrent, files: Files, response: Response
) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    return await files.intent(
        principal[0].id, body.purpose, body.content_type, body.size_bytes, body.sha256
    )


@router.put("/me/files/{file_id}/upload", status_code=204)
async def local_upload(
    file_id: uuid.UUID,
    files: Files,
    request: Request,
    token: str = Query(),
) -> None:
    limit = await files.staging_limit(file_id, token)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise ValidationFailed(details={"reason": "upload_size_exceeded"})
        body.extend(chunk)
    await files.staging(file_id, token, bytes(body))


@router.post("/me/files/{file_id}/complete")
async def complete(
    file_id: uuid.UUID, principal: RestrictedCurrent, files: Files
) -> dict[str, str]:
    return await files.complete(principal[0].id, file_id)


@router.get("/me/files/{file_id}/url")
async def file_url(
    file_id: uuid.UUID, principal: Current, files: Files, response: Response
) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    return await files.url(principal[0].id, file_id)


@router.get("/me/files/{file_id}/download")
async def local_download(file_id: uuid.UUID, files: Files, token: str = Query()) -> RawResponse:
    content, content_type = await files.download(file_id, token)
    return RawResponse(
        content,
        media_type=content_type,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )
