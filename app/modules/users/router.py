"""Authenticated profile and limited eligible marketplace views (G2)."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.ratelimit import DEFAULT_POLICIES, client_ip
from app.core.security import hmac_sha256
from app.modules.auth.router import Current
from app.modules.users.files import FileService
from app.modules.users.service import ProfileService, notice_catalogue
from app.modules.users.storage import make_storage

router = APIRouter(tags=["profiles"])
Role = Literal["worker", "employer"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MePatch(Strict):
    language: Literal["en", "hi", "or"] | None = None
    email: str | None = Field(default=None, max_length=255)


class AddRole(Strict):
    role: Role


class AdultDeclaration(Strict):
    date_of_birth: dt.date


class WorkerPatch(Strict):
    full_name: str | None = Field(default=None, max_length=80)
    gender: str | None = Field(default=None, max_length=32)
    photo_file_id: uuid.UUID | None = None
    experience_years: int | None = Field(default=None, ge=0, le=100)
    state_id: uuid.UUID | None = None
    district_id: uuid.UUID | None = None
    block_id: uuid.UUID | None = None
    locality_text: str | None = Field(default=None, max_length=500)
    pincode: str | None = Field(default=None, pattern=r"^[0-9]{6}$")


class EmployerPatch(Strict):
    employer_type: Literal["individual", "organisation"] | None = None
    display_name: str | None = Field(default=None, max_length=80)
    contact_person_name: str | None = Field(default=None, max_length=80)
    contact_person_role: str | None = Field(default=None, max_length=120)
    category_id: uuid.UUID | None = None
    state_id: uuid.UUID | None = None
    district_id: uuid.UUID | None = None
    block_id: uuid.UUID | None = None
    pincode: str | None = Field(default=None, pattern=r"^[0-9]{6}$")
    address_text: str | None = Field(default=None, max_length=500)
    gst_number: str | None = Field(default=None, max_length=32)
    labour_licence_number: str | None = Field(default=None, max_length=100)


class TradesBody(Strict):
    trade_ids: list[uuid.UUID] = Field(min_length=1)
    primary_trade_id: uuid.UUID


class AvailabilityBody(Strict):
    available: bool


class ConsentBody(Strict):
    role: Role
    consent_type: Literal["terms", "privacy_notice"]
    version: str = Field(max_length=64)
    granted: bool


class SubmitBody(Strict):
    role: Role


class DocumentBody(Strict):
    role: Role
    doc_type: Literal["labour_card", "e_shram", "gst", "other_id"]
    file_id: uuid.UUID


class ChangeBody(Strict):
    role: Role
    proposed_fields: dict[str, str] = Field(min_length=1, max_length=5)


def service(request: Request) -> ProfileService:
    return ProfileService(
        request.app.state.sessionmaker,
        request.app.state.clock,
        request.app.state.settings,
        request.app.state.settings_service,
    )


Svc = Annotated[ProfileService, Depends(service)]


def file_service(request: Request) -> FileService:
    storage = getattr(request.app.state, "private_storage", None)
    if storage is None:
        storage = make_storage(request.app.state.settings)
        request.app.state.private_storage = storage
    return FileService(
        request.app.state.sessionmaker,
        request.app.state.clock,
        request.app.state.settings,
        storage,
        getattr(request.app.state, "file_scanner", None),
    )


Files = Annotated[FileService, Depends(file_service)]


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


@router.get("/me")
async def get_me(principal: Current, svc: Svc, response: Response) -> dict[str, Any]:
    private(response)
    return await svc.me(principal[0].id)


@router.patch("/me")
async def patch_me(
    body: MePatch, principal: Current, svc: Svc, response: Response
) -> dict[str, Any]:
    private(response)
    return await svc.update_me(principal[0].id, body.language, body.email, body.model_fields_set)


@router.post("/me/roles")
async def add_role(body: AddRole, principal: Current, svc: Svc) -> dict[str, str]:
    return await svc.add_role(principal[0].id, body.role)


@router.post("/me/adult-declaration")
async def adult(body: AdultDeclaration, principal: Current, svc: Svc) -> dict[str, str]:
    return await svc.declare_adult(principal[0].id, body.date_of_birth)


@router.get("/me/worker-profile")
async def worker_profile(principal: Current, svc: Svc, response: Response) -> dict[str, Any]:
    private(response)
    return await svc.get_profile(principal[0].id, "worker")


@router.patch("/me/worker-profile")
async def patch_worker(body: WorkerPatch, principal: Current, svc: Svc) -> dict[str, Any]:
    return await svc.update_profile(principal[0].id, "worker", body.model_dump(exclude_unset=True))


@router.put("/me/worker-profile/trades")
async def trades(body: TradesBody, principal: Current, svc: Svc) -> list[dict[str, Any]]:
    return await svc.set_trades(principal[0].id, body.trade_ids, body.primary_trade_id)


@router.post("/me/worker-profile/availability")
async def availability(body: AvailabilityBody, principal: Current, svc: Svc) -> dict[str, Any]:
    return await svc.availability(principal[0].id, body.available)


@router.get("/me/employer-profile")
async def employer_profile(principal: Current, svc: Svc, response: Response) -> dict[str, Any]:
    private(response)
    return await svc.get_profile(principal[0].id, "employer")


@router.patch("/me/employer-profile")
async def patch_employer(body: EmployerPatch, principal: Current, svc: Svc) -> dict[str, Any]:
    return await svc.update_profile(
        principal[0].id, "employer", body.model_dump(exclude_unset=True)
    )


@router.get("/notices")
async def notices(request: Request) -> list[dict[str, str]]:
    return notice_catalogue(request.app.state.settings.app_env.value)


@router.get("/me/consents")
async def consents(principal: Current, svc: Svc, response: Response) -> list[dict[str, Any]]:
    private(response)
    return await svc.consents(principal[0].id)


@router.post("/me/consents")
async def consent(
    body: ConsentBody, principal: Current, svc: Svc, request: Request
) -> dict[str, str]:
    await request.app.state.rate_limiter.enforce(
        DEFAULT_POLICIES["default"], "ip:" + client_ip(request)
    )
    ip_hash = hmac_sha256(
        request.app.state.settings.otp_hmac_secret.get_secret_value(), client_ip(request)
    )
    return await svc.consent(
        principal[0].id,
        body.role,
        body.consent_type,
        body.version,
        body.granted,
        ip_hash,
        request.headers.get("user-agent", "")[:512],
    )


@router.post("/me/submit-for-review")
async def submit(body: SubmitBody, principal: Current, svc: Svc) -> dict[str, str]:
    return await svc.submit(principal[0].id, body.role)


@router.get("/me/verification-documents")
async def documents(principal: Current, svc: Svc, response: Response) -> list[dict[str, str]]:
    private(response)
    return await svc.documents(principal[0].id)


@router.post("/me/verification-documents")
async def document(body: DocumentBody, principal: Current, svc: Svc) -> dict[str, str]:
    return await svc.document(principal[0].id, body.role, body.doc_type, body.file_id)


@router.get("/me/profile-changes")
async def changes(principal: Current, svc: Svc) -> list[dict[str, Any]]:
    return await svc.changes(principal[0].id)


@router.post("/me/profile-changes")
async def change(body: ChangeBody, principal: Current, svc: Svc) -> dict[str, str]:
    return await svc.change(principal[0].id, body.role, body.proposed_fields)


@router.post("/me/profile-changes/{change_id}/withdraw")
async def withdraw(change_id: uuid.UUID, principal: Current, svc: Svc) -> dict[str, str]:
    return await svc.withdraw_change(principal[0].id, change_id)


@router.get("/workers/{user_id}")
async def public_worker(user_id: uuid.UUID, principal: Current, svc: Svc) -> dict[str, Any]:
    return await svc.public(user_id, "worker")


@router.get("/employers/{user_id}")
async def public_employer(user_id: uuid.UUID, principal: Current, svc: Svc) -> dict[str, Any]:
    return await svc.public(user_id, "employer")
