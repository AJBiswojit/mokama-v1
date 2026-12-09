"""Phone identity changes and pending lost-phone recovery requests."""

from __future__ import annotations

import datetime as dt
import re
import uuid
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.errors import Conflict, Unauthorized, ValidationFailed
from app.core.identity_crypto import IdentityCipher
from app.core.security import constant_time_compare, hmac_sha256, mask_phone
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession, File, PhoneChangeRequest, RecoveryEvidence, User
from app.modules.auth.otp import OtpService, normalize_phone


def _safe_recovery_text(value: str) -> bool:
    return bool(
        10 <= len(value.strip()) <= 500
        and not re.search(
            r"(?i)\b(password|passcode|otp|pin|cvv|bank account|upi pin|secret|aadhaar number)\b",
            value,
        )
    )


def recovery_old_identity(secret: str, user: User) -> str:
    verified = user.phone_verified_at.isoformat() if user.phone_verified_at else "unverified"
    return hmac_sha256(secret, f"old-phone:{user.id}:{user.phone_e164}:{verified}")


class PhoneChangeService:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[Any],
        otp: OtpService,
        secret: str,
        clock: Any,
        settings_service: Any,
        cipher: IdentityCipher | None = None,
    ):
        self.sessionmaker = sessionmaker
        self.otp = otp
        self.secret = secret
        self.clock = clock
        self.settings_service = settings_service
        self.cipher = cipher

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
        if lost_old and (evidence is None or not _safe_recovery_text(evidence)):
            raise ValidationFailed(details={"reason": "unsupported_recovery_explanation"})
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
            if existing or user.phone_e164 == target:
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
                recovery_path="lost_phone" if lost_old else None,
                old_identity_hash=recovery_old_identity(self.secret, user) if lost_old else None,
                reason="lost_phone_evidence:awaiting_documents" if lost_old else None,
            )
            if lost_old and self.cipher is not None and evidence is not None:
                row.encrypted_explanation = self.cipher.encrypt(
                    evidence.strip(), f"recovery-explanation:{request_id}"
                )
                row.reason = "lost_phone_evidence:explanation_recorded"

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
        # An encrypted explanation is not proof. Structured evidence follows verified OTP.
        if not _safe_recovery_text(evidence):
            raise ValidationFailed(details={"reason": "unsupported_recovery_explanation"})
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
                    explanation = (
                        self.cipher.encrypt(evidence.strip(), f"recovery-explanation:{request_id}")
                        if self.cipher is not None
                        else None
                    )
                    uow.session.raw.add(
                        PhoneChangeRequest(
                            id=request_id,
                            user_id=user.id,
                            masked_target=mask_phone(target),
                            target_phone_hmac=hmac_sha256(self.secret, target),
                            state="under_review",
                            expires_at=self.clock.now() + dt.timedelta(days=7),
                            not_before=self.clock.now() + dt.timedelta(hours=24),
                            reason="lost_phone_evidence:explanation_recorded"
                            if explanation
                            else "lost_phone_evidence:awaiting_documents",
                            encrypted_explanation=explanation,
                            recovery_path="lost_phone",
                            old_identity_hash=recovery_old_identity(self.secret, user),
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
    ) -> str | None:
        target = normalize_phone(target)
        # Check request binding before consuming a one-time new-phone proof.
        async with UnitOfWork(self.sessionmaker) as uow:
            candidate = (
                await uow.session.execute(
                    select(PhoneChangeRequest).where(
                        PhoneChangeRequest.id == request_id,
                        PhoneChangeRequest.target_phone_hmac == hmac_sha256(self.secret, target),
                        PhoneChangeRequest.state == "under_review",
                        PhoneChangeRequest.expires_at > self.clock.now(),
                        PhoneChangeRequest.reason.like("lost_phone_evidence:%"),
                    )
                )
            ).scalar_one_or_none()
            if candidate is None or candidate.new_phone_verified_at is not None:
                raise Unauthorized()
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
                if self.cipher is not None:
                    row.encrypted_target = self.cipher.encrypt(target, f"recovery-target:{row.id}")
                return self._recovery_capability(row)
        return None  # Unknown account: do not disclose account existence.

    def _recovery_capability(self, row: PhoneChangeRequest) -> str:
        assert row.new_phone_verified_at is not None
        expiry = min(row.expires_at, row.new_phone_verified_at + dt.timedelta(days=1))
        deadline = int(expiry.timestamp())
        payload = f"recovery-evidence:{row.id}:{row.target_phone_hmac}:{deadline}"
        return f"{deadline}.{hmac_sha256(self.secret, payload)}"

    async def recovery_request(self, request_id: uuid.UUID, capability: str) -> dict[str, Any]:
        """One request, verified phone, review state, short expiration, no session scope."""
        async with UnitOfWork(self.sessionmaker) as uow:
            row = (
                await uow.session.execute(
                    select(PhoneChangeRequest).where(
                        PhoneChangeRequest.id == request_id,
                        PhoneChangeRequest.state == "under_review",
                        PhoneChangeRequest.expires_at > self.clock.now(),
                        PhoneChangeRequest.new_phone_verified_at.is_not(None),
                        PhoneChangeRequest.reason.like("lost_phone_evidence:%"),
                    )
                )
            ).scalar_one_or_none()
            if row is None or row.new_phone_verified_at is None:
                raise Unauthorized()
            valid = self._recovery_capability(row)
            if (
                not constant_time_compare(capability, valid)
                or row.new_phone_verified_at + dt.timedelta(days=1) <= self.clock.now()
            ):
                raise Unauthorized()
            return {"user_id": row.user_id, "state": row.state, "expires_at": row.expires_at}
        raise AssertionError("unit of work suppressed a return")

    async def attach_recovery_evidence(
        self, request_id: uuid.UUID, capability: str, file_id: uuid.UUID, doc_type: str
    ) -> dict[str, str]:
        if doc_type not in {"labour_card", "e_shram", "gst", "other_id"}:
            raise ValidationFailed(details={"reason": "unsupported_document_type"})
        scope = await self.recovery_request(request_id, capability)
        async with UnitOfWork(self.sessionmaker) as uow:
            row = (
                await uow.session.execute(
                    select(PhoneChangeRequest)
                    .where(
                        PhoneChangeRequest.id == request_id,
                        PhoneChangeRequest.user_id == scope["user_id"],
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if (
                row is None
                or row.state != "under_review"
                or row.expires_at <= self.clock.now()
                or row.new_phone_verified_at is None
                or not constant_time_compare(capability, self._recovery_capability(row))
                or row.new_phone_verified_at + dt.timedelta(days=1) <= self.clock.now()
            ):
                raise Unauthorized()
            file = (
                await uow.session.execute(
                    select(File).where(
                        File.id == file_id,
                        File.owner_user_id == row.user_id,
                        File.purpose == "recovery_evidence",
                        File.recovery_request_id == request_id,
                        File.scanned_status == "clean",
                        File.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if file is None:
                raise Unauthorized()
            existing = (
                await uow.session.execute(
                    select(RecoveryEvidence).where(
                        RecoveryEvidence.request_id == request_id,
                        RecoveryEvidence.file_id == file_id,
                    )
                )
            ).scalar_one_or_none()
            if existing:
                return {"id": str(existing.id), "status": "pending_review"}
            evidence = RecoveryEvidence(
                request_id=request_id, user_id=row.user_id, file_id=file_id, doc_type=doc_type
            )
            uow.session.raw.add(evidence)
            await uow.session.flush()
            return {"id": str(evidence.id), "status": "pending_review"}
        raise AssertionError("unit of work suppressed a return")

    async def explain_recovery(
        self, request_id: uuid.UUID, capability: str, explanation: str
    ) -> None:
        """A short private note for reviewers; not an identity or approval proof."""
        if not _safe_recovery_text(explanation):
            raise ValidationFailed(details={"reason": "unsupported_recovery_explanation"})
        scope = await self.recovery_request(request_id, capability)
        async with UnitOfWork(self.sessionmaker) as uow:
            row = (
                await uow.session.execute(
                    select(PhoneChangeRequest)
                    .where(
                        PhoneChangeRequest.id == request_id,
                        PhoneChangeRequest.user_id == scope["user_id"],
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if (
                row is None
                or row.state != "under_review"
                or row.new_phone_verified_at is None
                or not constant_time_compare(capability, self._recovery_capability(row))
                or row.new_phone_verified_at + dt.timedelta(days=1) <= self.clock.now()
            ):
                raise Unauthorized()
            if row.reason != "lost_phone_evidence:awaiting_documents":
                raise Conflict(details={"reason": "explanation_already_recorded"})
            if self.cipher is None:
                from app.core.errors import ServiceUnavailable

                raise ServiceUnavailable()
            row.encrypted_explanation = self.cipher.encrypt(
                explanation.strip(), f"recovery-explanation:{row.id}"
            )
            row.reason = "lost_phone_evidence:explanation_recorded"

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
