"""Authenticated user-facing AI routes (Prompt 19). Currently: job-parse drafts.

Contract:
* Authenticated employer with an active role. Anonymous and worker-only callers are refused.
* The endpoint returns a draft only. It never creates, publishes or edits a job; only the
  confirmed ``POST /jobs`` path persists jobs.
* Every non-draft outcome (kill switch, missing provider, budget, invalid output, unknown outcome,
  replayed key) is the standard ``AI_UNAVAILABLE`` manual fallback. The client keeps the manual
  flow. Internal reasons never reach the response.
* Input refused by the pre-model sanitiser or over-length is a ``VALIDATION_FAILED`` error, not an
  AI fallback, because the caller can correct it.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.errors import Forbidden, ValidationFailed
from app.core.idempotency import validate_key
from app.db.models.enums import AIFeature
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.gate import AIGate
from app.modules.ai.job_parse import parse_job_text
from app.modules.ai.speech import transcribe_speech
from app.modules.ai.speech_upload import read_speech_upload
from app.modules.auth.router import Current

router = APIRouter(tags=["ai"])

Key = Annotated[str | None, Header(alias="Idempotency-Key")]


class JobParseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4000)


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _require_active_employer(current: Any) -> Any:
    user, _session_row, roles = current
    if not any(r.role == "employer" and r.role_status == "active" for r in roles):
        raise Forbidden(details={"reason": "role_not_active"})
    return user


@router.post("/ai/job-parse", status_code=200)
async def job_parse(
    body: JobParseBody,
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    user = _require_active_employer(current)
    key = validate_key(idempotency_key)
    settings = request.app.state.settings
    gate = AIGate.from_settings(
        ai_enabled=settings.ai_enabled, ai_disabled_features=settings.ai_disabled_features
    )
    provider = getattr(request.app.state, "llm_provider", None)
    outcome = await parse_job_text(
        request.app.state.sessionmaker,
        gate=gate,
        provider=provider,
        account=user.id,
        text=body.text,
        key=key,
        now=request.app.state.clock.now(),
        production=settings.is_production,
        quota_client=getattr(request.app.state, "redis", None),
    )
    if outcome.status == "draft" and outcome.draft is not None:
        response = JSONResponse(
            content={"status": "draft", "draft": outcome.draft.model_dump(mode="json")},
            status_code=200,
        )
        _no_store(response)
        return response
    if outcome.reason in {"input_refused", "input_too_long"}:
        raise ValidationFailed(details={"errors": [{"field": "text", "reason": outcome.reason}]})
    raise AIUnavailableError(details={"reason": outcome.reason or "unavailable"})


@router.post("/ai/stt", status_code=200)
async def speech_to_text(
    request: Request,
    current: Current,
    idempotency_key: Key = None,
) -> JSONResponse:
    """Transcribe one WAV clip (multipart: ``file`` and ``language``) for an active employer.

    The transcript is returned once, privately (``Cache-Control: no-store``). Nothing is stored.
    Every non-transcript outcome is the standard ``AI_UNAVAILABLE`` fallback.
    """
    user = _require_active_employer(current)
    key = validate_key(idempotency_key)
    settings = request.app.state.settings
    gate = AIGate.from_settings(
        ai_enabled=settings.ai_enabled, ai_disabled_features=settings.ai_disabled_features
    )
    # Checked before the body is read, so a disabled feature never receives or spools audio.
    gate.require(AIFeature.STT)
    upload = await read_speech_upload(request.stream(), request.headers.get("content-type", ""))
    outcome = await transcribe_speech(
        request.app.state.sessionmaker,
        gate=gate,
        provider=getattr(request.app.state, "stt_provider", None),
        account=user.id,
        audio=upload.audio,
        media_type=upload.part_media_type,
        locale=upload.language,
        key=key,
        now=request.app.state.clock.now(),
        audio_secret=settings.app_secret.get_secret_value().encode("utf-8"),
        production=settings.is_production,
        quota_client=getattr(request.app.state, "redis", None),
    )
    if outcome.status == "transcript" and outcome.transcript is not None:
        response = JSONResponse(
            content={
                "status": "transcript",
                "locale": outcome.locale,
                "transcript": outcome.transcript,
                "requested_language": outcome.requested_language,
                "detected_language": outcome.detected_language,
                "review_required": outcome.review_required,
                "review_reason": outcome.review_reason,
            },
            status_code=200,
        )
        _no_store(response)
        return response
    raise AIUnavailableError(details={"reason": outcome.reason or "unavailable"})
