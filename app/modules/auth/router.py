"""Public and authenticated user authentication routes (Part G1)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from app.core.errors import Forbidden, ServiceUnavailable, Unauthorized
from app.core.i18n import parse_accept_language
from app.core.identity_crypto import IdentityCipher
from app.core.ratelimit import DEFAULT_POLICIES, client_ip
from app.core.security import hmac_sha256
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession, OTPEvent, User, UserRoleAssignment
from app.modules.auth.captcha import CaptchaVerifier, TurnstileVerifier
from app.modules.auth.otp import DeliveryReceipt, OtpSender, OtpService, normalize_phone
from app.modules.auth.recovery import PhoneChangeService
from app.modules.auth.service import AuthService

router = APIRouter(prefix="/auth", tags=["authentication"])


class _PhoneBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("phone", check_fields=False)
    @classmethod
    def _normalize(cls, value: str) -> str:
        return normalize_phone(value)


class _OtpBody(_PhoneBody):
    @field_validator("purpose", check_fields=False)
    @classmethod
    def _valid_purpose(cls, value: str) -> str:
        value = value.lower()
        if value not in {"login", "register", "pin_reset", "phone_change_old", "phone_change_new"}:
            raise ValueError("unsupported OTP purpose")
        return value


class OtpSendBody(_OtpBody):
    phone: str = Field(min_length=1, max_length=40)
    purpose: str = Field(min_length=1, max_length=32)
    role_intent: str | None = Field(default=None, pattern=r"^(worker|employer)$")
    captcha_token: str | None = Field(default=None, max_length=4096)
    device_label: str | None = Field(default=None, max_length=128)

    @field_validator("purpose")
    @classmethod
    def _public_issuance_purpose(cls, value: str) -> str:
        if value not in {"login", "register", "pin_reset"}:
            raise ValueError("unsupported OTP purpose")
        return value


class OtpVerifyBody(_OtpBody):
    phone: str = Field(min_length=1, max_length=40)
    purpose: str = Field(min_length=1, max_length=32)
    challenge_id: str

    @field_validator("purpose")
    @classmethod
    def _authentication_purpose(cls, value: str) -> str:
        if value not in {"login", "register"}:
            raise ValueError("unsupported authentication purpose")
        return value

    code: str = Field(pattern=r"^[0-9]{6}$")
    role_intent: str | None = None
    device_label: str | None = Field(default=None, max_length=128)


class RefreshBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refresh_token: str = Field(min_length=32, max_length=256)


class PinLoginBody(_PhoneBody):
    phone: str = Field(min_length=1, max_length=40)
    pin: str = Field(min_length=1, max_length=32)
    device_label: str | None = Field(default=None, max_length=128)


class PinBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pin: str = Field(min_length=1, max_length=32)


class PinResetBody(_PhoneBody):
    phone: str = Field(min_length=1, max_length=40)
    challenge_id: str
    code: str = Field(pattern=r"^[0-9]{6}$")
    pin: str = Field(min_length=1, max_length=32)


class PhoneStartBody(_PhoneBody):
    phone: str = Field(min_length=1, max_length=40)
    lost_old_phone: bool = False
    recovery_evidence: str | None = Field(default=None, max_length=500)


class PhoneConfirmBody(_PhoneBody):
    request_id: uuid.UUID
    phone: str = Field(min_length=1, max_length=40)
    challenge_id: str
    code: str = Field(pattern=r"^[0-9]{6}$")


class PhoneRecoveryStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_phone: str = Field(min_length=1, max_length=40)
    new_phone: str = Field(min_length=1, max_length=40)
    evidence: str = Field(min_length=10, max_length=500)
    captcha_token: str | None = Field(default=None, max_length=4096)

    @field_validator("account_phone", "new_phone")
    @classmethod
    def _normalize_recovery_phone(cls, value: str) -> str:
        return normalize_phone(value)


class PhoneRecoveryConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: uuid.UUID
    new_phone: str = Field(min_length=1, max_length=40)
    challenge_id: str
    code: str = Field(pattern=r"^[0-9]{6}$")

    @field_validator("new_phone")
    @classmethod
    def _normalize_recovery_phone(cls, value: str) -> str:
        return normalize_phone(value)


class _UnavailableSender:
    async def send(self, *, phone_e164: str, code: str, purpose: str) -> DeliveryReceipt:
        raise ServiceUnavailable(details={"reason": "sms_provider_not_configured"})


def _otp(request: Request) -> OtpService:
    existing = getattr(request.app.state, "otp_service", None)
    if existing is None:
        settings = request.app.state.settings
        sender: OtpSender = getattr(request.app.state, "otp_sender", _UnavailableSender())
        secret = settings.otp_hmac_secret.get_secret_value()

        async def record_event(
            phone: str, purpose: str, status: str, message_id: str | None, ip: str
        ) -> None:
            async with UnitOfWork(request.app.state.sessionmaker) as uow:
                uow.session.raw.add(
                    OTPEvent(
                        phone_hash=hmac_sha256(secret, phone),
                        purpose=purpose,
                        channel="sms",
                        provider_message_id=message_id,
                        status=status,
                        ip_hash=hmac_sha256(secret, ip),
                    )
                )

        existing = OtpService(
            request.app.state.redis,
            request.app.state.settings_service,
            sender,
            secret,
            event_recorder=record_event,
        )
        request.app.state.otp_service = existing
    return existing


def _runtime(request: Request) -> AuthService:
    service = getattr(request.app.state, "auth_service", None)
    if service is None:
        service = AuthService(
            sessionmaker=request.app.state.sessionmaker,
            settings=request.app.state.settings,
            clock=request.app.state.clock,
            otp=_otp(request),
            settings_service=request.app.state.settings_service,
        )
        request.app.state.auth_service = service
    return service


def _phone_service(request: Request) -> PhoneChangeService:
    service = getattr(request.app.state, "phone_change_service", None)
    if service is None:
        settings = request.app.state.settings
        service = PhoneChangeService(
            request.app.state.sessionmaker,
            _otp(request),
            settings.otp_hmac_secret.get_secret_value(),
            request.app.state.clock,
            request.app.state.settings_service,
            IdentityCipher(settings.identity_encryption_keys)
            if settings.identity_encryption_keys
            else None,
        )
        request.app.state.phone_change_service = service
    return service


async def current_user(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> tuple[User, AuthSession, list[UserRoleAssignment]]:
    await _enforce_limit(request, "default")
    if not authorization or not authorization.startswith("Bearer "):
        raise Unauthorized(details={"reason": "authentication_required"})
    return await _runtime(request).authenticate_access(authorization[7:])


Current = Annotated[tuple[User, AuthSession, list[UserRoleAssignment]], Depends(current_user)]


async def current_user_restricted(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> tuple[User, AuthSession, list[UserRoleAssignment]]:
    """OD-8 restricted authentication: suspended accounts may reach only the
    narrow dispute/wage routes that opt into this dependency explicitly."""
    await _enforce_limit(request, "default")
    if not authorization or not authorization.startswith("Bearer "):
        raise Unauthorized(details={"reason": "authentication_required"})
    return await _runtime(request).authenticate_restricted_access(authorization[7:])


RestrictedCurrent = Annotated[
    tuple[User, AuthSession, list[UserRoleAssignment]], Depends(current_user_restricted)
]


def require_active_role(role: str) -> Callable[..., Any]:
    """Reusable router guard; state-changing services must recheck within their UoW."""

    async def dependency(principal: Current) -> tuple[User, AuthSession, list[UserRoleAssignment]]:
        if not any(item.role == role and item.role_status == "active" for item in principal[2]):
            raise Forbidden(details={"reason": "role_not_active"})
        return principal

    return dependency


async def _enforce_limit(request: Request, policy_name: str) -> None:
    limiter = request.app.state.rate_limiter
    await limiter.enforce(DEFAULT_POLICIES[policy_name], "ip:" + client_ip(request))


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


async def _verify_captcha(request: Request, token: str | None) -> None:
    settings = request.app.state.settings
    if settings.captcha_provider == "disabled":
        return
    verifier: CaptchaVerifier | None = getattr(request.app.state, "captcha_verifier", None)
    if verifier is None and settings.captcha_provider == "turnstile" and settings.captcha_secret:
        verifier = TurnstileVerifier(settings.captcha_secret)
        request.app.state.captcha_verifier = verifier
    if verifier is None or not token:
        raise ServiceUnavailable(details={"reason": "captcha_unavailable"})
    if not await verifier.verify(token, client_ip(request)):
        raise Forbidden(details={"reason": "captcha_failed"})


@router.post("/otp/send", status_code=202)
async def otp_send(body: OtpSendBody, request: Request, response: Response) -> dict[str, Any]:
    _no_store(response)
    await _enforce_limit(request, "otp_request")
    await _verify_captcha(request, body.captcha_token)
    challenge = await _runtime(request).request_otp(
        phone=body.phone,
        purpose=body.purpose,
        ip=client_ip(request),
        device=body.device_label or "unlabeled",
        context=body.role_intent or "",
    )
    return {
        "status": "provider_accepted",
        "delivery_confirmed": False,
        "challenge_id": challenge,
        "message": "Delivery provider accepted the request; handset delivery is not confirmed.",
    }


@router.post("/otp/verify")
async def otp_verify(body: OtpVerifyBody, request: Request, response: Response) -> dict[str, Any]:
    _no_store(response)
    await _enforce_limit(request, "otp_verify")
    return await _runtime(request).verify_otp(
        phone=body.phone,
        purpose=body.purpose,
        challenge=body.challenge_id,
        code=body.code,
        role_intent=body.role_intent,
        device=body.device_label,
        ip=client_ip(request),
        user_agent=request.headers.get("user-agent"),
        context=body.role_intent or "",
        language=parse_accept_language(request.headers.get("accept-language")),
    )


@router.post("/refresh")
async def refresh(body: RefreshBody, request: Request, response: Response) -> dict[str, str]:
    _no_store(response)
    await _enforce_limit(request, "login")
    return await _runtime(request).refresh(
        body.refresh_token, ip=client_ip(request), user_agent=request.headers.get("user-agent")
    )


@router.post("/pin/login")
async def pin_login(body: PinLoginBody, request: Request, response: Response) -> dict[str, Any]:
    _no_store(response)
    policy = DEFAULT_POLICIES["login"]
    limiter = request.app.state.rate_limiter
    await limiter.enforce(policy, "ip:" + client_ip(request))
    account_scope = hmac_sha256(
        request.app.state.settings.otp_hmac_secret.get_secret_value(), normalize_phone(body.phone)
    )
    await limiter.enforce(policy, "account:" + account_scope)
    return await _runtime(request).pin_login(
        body.phone,
        body.pin,
        device=body.device_label,
        ip=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@router.post("/pin/set", status_code=204)
async def pin_set(body: PinBody, request: Request, principal: Current) -> Response:
    user, session, _ = principal
    if (
        session.auth_method != "otp"
        or (request.app.state.clock.now() - session.issued_at).total_seconds() > 600
    ):
        raise Unauthorized(details={"reason": "recent_otp_authentication_required"})
    await _runtime(request).set_pin(user.id, session.id, body.pin)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/pin/reset", status_code=204)
async def pin_reset(body: PinResetBody, request: Request, response: Response) -> Response:
    _no_store(response)
    await _enforce_limit(request, "otp_verify")
    await _runtime(request).reset_pin_with_otp(
        phone=body.phone, challenge=body.challenge_id, code=body.code, pin=body.pin
    )
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/logout", status_code=204)
async def logout(request: Request, principal: Current) -> Response:
    user, session, _ = principal
    await _runtime(request).revoke_family(user.id, session.family_id)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/logout-all", status_code=204)
async def logout_all(request: Request, principal: Current) -> Response:
    user, _, _ = principal
    await _runtime(request).revoke_family(user.id)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get("/sessions")
async def sessions(request: Request, principal: Current) -> dict[str, Any]:
    user, _, _ = principal
    return {"sessions": await _runtime(request).sessions(user.id)}


@router.delete("/sessions/{session_id}", status_code=204)
async def revoke_session(session_id: uuid.UUID, request: Request, principal: Current) -> Response:
    user, _, _ = principal
    async with UnitOfWork(request.app.state.sessionmaker) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(AuthSession).where(
                        AuthSession.family_id == session_id, AuthSession.user_id == user.id
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            raise Unauthorized(details={"reason": "session_not_found"})
        for row in rows:
            if row.revoked_at is None:
                row.revoked_at = request.app.state.clock.now()
                row.revoke_reason = "user_revoked"
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/phone-recovery/start", status_code=202)
async def phone_recovery_start(
    body: PhoneRecoveryStartBody, request: Request, response: Response
) -> dict[str, str]:
    _no_store(response)
    await _enforce_limit(request, "otp_request")
    await _verify_captcha(request, body.captcha_token)
    result = await _phone_service(request).start_lost_public(
        account_phone=body.account_phone,
        target=body.new_phone,
        evidence=body.evidence,
        ip=client_ip(request),
        device="untrusted-recovery-client",
    )
    return {
        "status": "pending_review",
        "request_id": result["request_id"],
        "challenge_id": result["challenge_id"],
    }


@router.post("/phone-recovery/confirm", status_code=202)
async def phone_recovery_confirm(
    body: PhoneRecoveryConfirmBody, request: Request, response: Response
) -> dict[str, str]:
    _no_store(response)
    await _enforce_limit(request, "otp_verify")
    capability = await _phone_service(request).confirm_lost_public(
        request_id=body.request_id,
        target=body.new_phone,
        challenge=body.challenge_id,
        code=body.code,
    )
    result = {"status": "pending_review"}
    if capability is not None:
        result["recovery_capability"] = capability
    return result


@router.post("/phone-change/start", status_code=202)
async def phone_change_start(
    body: PhoneStartBody, request: Request, principal: Current
) -> dict[str, str]:
    user, session, _ = principal
    if not body.lost_old_phone and (
        session.auth_method not in {"otp", "pin"}
        or (request.app.state.clock.now() - session.issued_at).total_seconds() > 600
    ):
        raise Unauthorized(details={"reason": "recent_authentication_required"})
    if body.lost_old_phone and not body.recovery_evidence:
        raise Forbidden(details={"reason": "recovery_evidence_required"})
    return await _phone_service(request).start(
        user_id=user.id,
        target=body.phone,
        lost_old=body.lost_old_phone,
        evidence=body.recovery_evidence,
        ip=client_ip(request),
        device="untrusted-client",
    )


@router.post("/phone-change/confirm-old")
async def phone_change_confirm_old(
    body: PhoneConfirmBody, request: Request, principal: Current
) -> dict[str, str]:
    user, _, _ = principal
    return await _phone_service(request).confirm_old(
        user_id=user.id,
        request_id=body.request_id,
        target=body.phone,
        challenge=body.challenge_id,
        code=body.code,
        ip=client_ip(request),
        device="untrusted-client",
    )


@router.post("/phone-change/confirm-new", status_code=204)
async def phone_change_confirm_new(
    body: PhoneConfirmBody, request: Request, principal: Current
) -> Response:
    user, _, _ = principal
    await _phone_service(request).confirm_new(
        user_id=user.id,
        request_id=body.request_id,
        target=body.phone,
        challenge=body.challenge_id,
        code=body.code,
    )
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


__all__ = ["current_user", "router"]
