"""Phone identity changes and pending lost-phone recovery requests."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.errors import Conflict, Unauthorized
from app.core.security import hmac_sha256, mask_phone
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession, PhoneChangeRequest, User
from app.modules.auth.otp import OtpService, normalize_phone


class PhoneChangeService:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[Any],
        otp: OtpService,
        secret: str,
        clock: Any,
        settings_service: Any,
    ):
        self.sessionmaker = sessionmaker
        self.otp = otp
        self.secret = secret
        self.clock = clock
        self.settings_service = settings_service

    async def start(
        self,
        *,
        user_id: uuid.UUID,
        target: str,
        lost_old: bool,
        evidence: str | None,
        ip: str,
        device: str,
    ) -> dict[str, str]:
        target = normalize_phone(target)
        if evidence and len(evidence) > 2000:
            raise Conflict(details={"reason": "recovery_evidence_invalid"})
        request_id = uuid.uuid4()
        async with UnitOfWork(self.sessionmaker) as uow:
            user = (
                await uow.session.execute(select(User).where(User.id == user_id).with_for_update())
            ).scalar_one_or_none()
            if user is None or user.deleted_at is not None:
                raise Unauthorized()
            duplicate = (
                await uow.session.execute(
                    select(User.id).where(User.phone_e164 == target, User.id != user_id)
                )
            ).scalar_one_or_none()
            if duplicate:
                raise Conflict(details={"reason": "phone_unavailable"})
            existing = (
                (
                    await uow.session.execute(
                        select(PhoneChangeRequest)
                        .where(
                            PhoneChangeRequest.user_id == user_id,
                            PhoneChangeRequest.state.in_(["pending_verification", "under_review"]),
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .first()
            )
            if existing:
                raise Conflict(details={"reason": "phone_change_pending"})
            row = PhoneChangeRequest(
                id=request_id,
                user_id=user_id,
                masked_target=mask_phone(target),
                target_phone_hmac=hmac_sha256(self.secret, target),
                state="under_review" if lost_old else "pending_verification",
                expires_at=self.clock.now()
                + (dt.timedelta(days=7) if lost_old else dt.timedelta(hours=24)),
                not_before=(self.clock.now() + dt.timedelta(hours=24)) if lost_old else None,
                reason=("lost_old_phone; evidence=" + (evidence or "pending"))
                if lost_old
                else None,
            )
            uow.session.raw.add(row)
            await uow.session.flush()
            current_phone = user.phone_e164
        try:
            if lost_old:
                challenge = await self.otp.issue(
                    phone=target,
                    purpose="phone_change_new",
                    ip=ip,
                    device=device,
                    context=str(request_id),
                )
                return {
                    "request_id": str(request_id),
                    "challenge_id": challenge,
                    "state": "under_review",
                }
            challenge = await self.otp.issue(
                phone=current_phone,
                purpose="phone_change_old",
                ip=ip,
                device=device,
                context=str(request_id),
            )
            return {
                "request_id": str(request_id),
                "challenge_id": challenge,
                "state": "pending_verification",
            }
        except Exception:
            async with UnitOfWork(self.sessionmaker) as uow:
                failed = (
                    await uow.session.execute(
                        select(PhoneChangeRequest)
                        .where(PhoneChangeRequest.id == request_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if failed is not None:
                    failed.state = "expired"
            raise

    async def start_lost_public(
        self,
        *,
        account_phone: str,
        target: str,
        evidence: str,
        ip: str,
        device: str,
    ) -> dict[str, str]:
        """Create only a pending recovery request; never change identity here."""
        account_phone = normalize_phone(account_phone)
        target = normalize_phone(target)
        request_id = uuid.uuid4()
        challenge = await self.otp.issue(
            phone=target,
            purpose="phone_change_new",
            ip=ip,
            device=device,
            context=str(request_id),
        )
        async with UnitOfWork(self.sessionmaker) as uow:
            user = (
                await uow.session.execute(
                    select(User).where(User.phone_e164 == account_phone).with_for_update()
                )
            ).scalar_one_or_none()
            if user is not None and user.deleted_at is None and account_phone != target:
                pending = (
                    await uow.session.execute(
                        select(PhoneChangeRequest.id).where(
                            PhoneChangeRequest.user_id == user.id,
                            PhoneChangeRequest.state == "under_review",
                            PhoneChangeRequest.expires_at > self.clock.now(),
                        )
                    )
                ).scalar_one_or_none()
                if pending is None:
                    uow.session.raw.add(
                        PhoneChangeRequest(
                            id=request_id,
                            user_id=user.id,
                            masked_target=mask_phone(target),
                            target_phone_hmac=hmac_sha256(self.secret, target),
                            state="under_review",
                            expires_at=self.clock.now() + dt.timedelta(days=7),
                            not_before=self.clock.now() + dt.timedelta(hours=24),
                            reason="lost_phone_evidence:" + evidence,
                        )
                    )
        return {
            "request_id": str(request_id),
            "challenge_id": challenge,
            "state": "under_review",
        }

    async def confirm_lost_public(
        self,
        *,
        request_id: uuid.UUID,
        target: str,
        challenge: str,
        code: str,
    ) -> None:
        target = normalize_phone(target)
        attempts = await self.settings_service.get_fresh("OTP_MAX_ATTEMPTS")
        valid = await self.otp.verify(
            phone=target,
            purpose="phone_change_new",
            challenge=challenge,
            code=code,
            max_attempts=attempts,
            context=str(request_id),
        )
        if not valid:
            raise Unauthorized()
        async with UnitOfWork(self.sessionmaker) as uow:
            row = (
                await uow.session.execute(
                    select(PhoneChangeRequest)
                    .where(
                        PhoneChangeRequest.id == request_id,
                        PhoneChangeRequest.target_phone_hmac == hmac_sha256(self.secret, target),
                        PhoneChangeRequest.state == "under_review",
                        PhoneChangeRequest.expires_at > self.clock.now(),
                        PhoneChangeRequest.reason.like("lost_phone_evidence:%"),
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is not None and row.new_phone_verified_at is None:
                row.new_phone_verified_at = self.clock.now()

    async def confirm_old(
        self,
        *,
        user_id: uuid.UUID,
        request_id: uuid.UUID,
        target: str,
        challenge: str,
        code: str,
        ip: str,
        device: str,
    ) -> dict[str, str]:
        target = normalize_phone(target)
        async with UnitOfWork(self.sessionmaker) as uow:
            row = (
                await uow.session.execute(
                    select(PhoneChangeRequest)
                    .where(
                        PhoneChangeRequest.id == request_id, PhoneChangeRequest.user_id == user_id
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            user = (
                await uow.session.execute(select(User).where(User.id == user_id))
            ).scalar_one_or_none()
            if (
                row is None
                or user is None
                or row.state != "pending_verification"
                or row.expires_at <= self.clock.now()
                or row.target_phone_hmac != hmac_sha256(self.secret, target)
            ):
                raise Unauthorized()
            phone = user.phone_e164
            already_verified = row.reason == "old_phone_verified"
        if not already_verified:
            attempts = await self.settings_service.get_fresh("OTP_MAX_ATTEMPTS")
            valid = await self.otp.verify(
                phone=phone,
                purpose="phone_change_old",
                challenge=challenge,
                code=code,
                max_attempts=attempts,
                context=str(request_id),
            )
            if not valid:
                raise Unauthorized()
            async with UnitOfWork(self.sessionmaker) as uow:
                row = (
                    await uow.session.execute(
                        select(PhoneChangeRequest)
                        .where(
                            PhoneChangeRequest.id == request_id,
                            PhoneChangeRequest.user_id == user_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if row is None or row.state != "pending_verification":
                    raise Unauthorized()
                row.reason = "old_phone_verified"
        new_challenge = await self.otp.issue(
            phone=target, purpose="phone_change_new", ip=ip, device=device, context=str(request_id)
        )
        return {
            "request_id": str(request_id),
            "challenge_id": new_challenge,
            "state": "new_phone_verification_sent",
        }

    async def confirm_new(
        self, *, user_id: uuid.UUID, request_id: uuid.UUID, target: str, challenge: str, code: str
    ) -> None:
        target = normalize_phone(target)
        async with UnitOfWork(self.sessionmaker) as uow:
            candidate = (
                await uow.session.execute(
                    select(PhoneChangeRequest).where(
                        PhoneChangeRequest.id == request_id,
                        PhoneChangeRequest.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if (
                candidate is None
                or candidate.expires_at <= self.clock.now()
                or candidate.target_phone_hmac != hmac_sha256(self.secret, target)
                or not (
                    (
                        candidate.state == "pending_verification"
                        and candidate.reason == "old_phone_verified"
                    )
                    or (
                        candidate.state == "under_review"
                        and candidate.reason is not None
                        and candidate.reason.startswith("lost_old_phone")
                    )
                )
            ):
                raise Unauthorized()
        attempts = await self.settings_service.get_fresh("OTP_MAX_ATTEMPTS")
        if not await self.otp.verify(
            phone=target,
            purpose="phone_change_new",
            challenge=challenge,
            code=code,
            max_attempts=attempts,
            context=str(request_id),
        ):
            raise Unauthorized()
        async with UnitOfWork(self.sessionmaker) as uow:
            row = (
                await uow.session.execute(
                    select(PhoneChangeRequest)
                    .where(
                        PhoneChangeRequest.id == request_id, PhoneChangeRequest.user_id == user_id
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            user = (
                await uow.session.execute(select(User).where(User.id == user_id).with_for_update())
            ).scalar_one_or_none()
            if (
                row is None
                or user is None
                or row.expires_at <= self.clock.now()
                or row.target_phone_hmac != hmac_sha256(self.secret, target)
            ):
                raise Unauthorized()
            if (
                row.state == "under_review"
                and row.reason
                and row.reason.startswith("lost_old_phone")
            ):
                if row.new_phone_verified_at is None:
                    row.new_phone_verified_at = self.clock.now()
                return
            if row.state != "pending_verification" or row.reason != "old_phone_verified":
                raise Unauthorized()
            duplicate = (
                await uow.session.execute(
                    select(User.id).where(User.phone_e164 == target, User.id != user_id)
                )
            ).scalar_one_or_none()
            if duplicate:
                raise Conflict(details={"reason": "phone_unavailable"})
            user.phone_e164 = target
            user.phone_verified_at = self.clock.now()
            row.state = "completed"
            row.completed_at = self.clock.now()
            await uow.session.execute(
                update(AuthSession)
                .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
                .values(revoked_at=self.clock.now(), revoke_reason="phone_changed")
            )


__all__ = ["PhoneChangeService"]
