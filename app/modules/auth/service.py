"""Authentication use-cases. Transactions are owned here through the shared UoW."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import uuid
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import Settings
from app.core.errors import Conflict, Forbidden, Unauthorized
from app.core.security import hash_password, hmac_sha256, verify_password
from app.core.uow import UnitOfWork
from app.db.models.identity import AuthSession, User, UserRoleAssignment
from app.modules.auth.otp import OtpService
from app.modules.auth.tokens import decode_access, issue_access, new_refresh_token


def _invalid_credentials() -> Unauthorized:
    return Unauthorized(details={"reason": "invalid_credentials"})


class AuthService:
    def __init__(
        self,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        settings: Settings,
        clock: Clock,
        otp: OtpService,
        settings_service: Any,
    ):
        self.sessionmaker = sessionmaker
        self.settings = settings
        self.clock = clock
        self.otp = otp
        self.settings_service = settings_service
        self._pin_slots = asyncio.Semaphore(4)

    def _now(self) -> dt.datetime:
        return self.clock.now().astimezone(dt.UTC)

    async def _new_session(
        self,
        uow: UnitOfWork,
        user: User,
        role_names: list[str],
        *,
        device: str | None,
        ip: str | None,
        user_agent: str | None,
        auth_method: str = "otp",
    ) -> dict[str, str]:
        now = self._now()
        family_id = uuid.uuid4()
        refresh = new_refresh_token()
        session = AuthSession(
            user_id=user.id,
            family_id=family_id,
            token_hash=hashlib.sha256(refresh.encode()).hexdigest(),
            device_label=(device or "")[:128] or None,
            ip_hash=hmac_sha256(self.settings.otp_hmac_secret.get_secret_value(), ip or "")
            if ip
            else None,
            user_agent=(user_agent or "")[:512] or None,
            auth_method=auth_method,
            issued_at=now,
            expires_at=now + dt.timedelta(days=self.settings.refresh_ttl_days),
        )
        uow.session.raw.add(session)
        await uow.session.flush()
        access = issue_access(
            self.settings, user_id=user.id, session_id=session.id, roles=role_names, now=now
        )
        return {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": "Bearer",
            "expires_in": str(self.settings.access_ttl_seconds),
        }

    async def request_otp(
        self,
        *,
        phone: str,
        purpose: str,
        ip: str,
        device: str,
        context: str = "",
    ) -> str:
        return await self.otp.issue(
            phone=phone, purpose=purpose, ip=ip, device=device, context=context
        )

    async def verify_otp(
        self,
        *,
        phone: str,
        purpose: str,
        challenge: str,
        code: str,
        role_intent: str | None,
        device: str | None,
        ip: str | None,
        user_agent: str | None,
        context: str = "",
    ) -> dict[str, Any]:
        if purpose not in {"login", "register"}:
            raise _invalid_credentials()
        max_attempts = await self.settings_service.get_fresh("OTP_MAX_ATTEMPTS")
        if not await self.otp.verify(
            phone=phone,
            purpose=purpose,
            challenge=challenge,
            code=code,
            max_attempts=max_attempts,
            context=context,
        ):
            raise _invalid_credentials()
        normalized = self._normalize(phone)
        try:
            async with UnitOfWork(self.sessionmaker) as uow:
                user = (
                    await uow.session.execute(
                        select(User).where(User.phone_e164 == normalized).with_for_update()
                    )
                ).scalar_one_or_none()
                if user is None:
                    if purpose not in {"register", "login"}:
                        raise _invalid_credentials()
                    if role_intent not in {"worker", "employer"}:
                        raise Forbidden(details={"reason": "role_intent_required"})
                    user = User(
                        phone_e164=normalized,
                        phone_verified_at=self._now(),
                        status="phone_verified",
                        preferred_role=role_intent,
                    )
                    uow.session.raw.add(user)
                    await uow.session.flush()
                    assignment = UserRoleAssignment(
                        user_id=user.id, role=role_intent, role_status="incomplete"
                    )
                    uow.session.raw.add(assignment)
                    await uow.session.flush()
                else:
                    if user.deleted_at is not None or user.status in {
                        "deleted",
                        "suspended",
                        "rejected",
                    }:
                        raise _invalid_credentials()
                    roles = list(
                        (
                            await uow.session.execute(
                                select(UserRoleAssignment.role).where(
                                    UserRoleAssignment.user_id == user.id
                                )
                            )
                        ).scalars()
                    )
                    if (
                        role_intent
                        and role_intent not in roles
                        and purpose in {"login", "register"}
                    ):
                        if role_intent not in {"worker", "employer"}:
                            raise Forbidden(details={"reason": "invalid_role"})
                        uow.session.raw.add(
                            UserRoleAssignment(
                                user_id=user.id, role=role_intent, role_status="incomplete"
                            )
                        )
                        await uow.session.flush()
                role_rows = (
                    (
                        await uow.session.execute(
                            select(UserRoleAssignment).where(UserRoleAssignment.user_id == user.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                tokens = await self._new_session(
                    uow,
                    user,
                    [r.role for r in role_rows],
                    device=device,
                    ip=ip,
                    user_agent=user_agent,
                )
                return {
                    "user_id": str(user.id),
                    "status": user.status,
                    "roles": [{"role": r.role, "status": r.role_status} for r in role_rows],
                    **tokens,
                }
        except IntegrityError as exc:
            # The one-phone unique constraint arbitrates concurrent registration.
            raise Conflict(details={"reason": "registration_conflict"}) from exc
        raise AssertionError("unreachable authentication transaction exit")

    @staticmethod
    def _normalize(phone: str) -> str:
        from app.modules.auth.otp import normalize_phone

        return normalize_phone(phone)

    async def authenticate_access(
        self, token: str
    ) -> tuple[User, AuthSession, list[UserRoleAssignment]]:
        claims = decode_access(self.settings, token, now=self._now())
        async with UnitOfWork(self.sessionmaker) as uow:
            session = (
                await uow.session.execute(
                    select(AuthSession)
                    .where(AuthSession.id == uuid.UUID(claims["sid"]))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            user = (
                await uow.session.execute(
                    select(User).where(User.id == uuid.UUID(claims["sub"])).with_for_update()
                )
            ).scalar_one_or_none()
            if (
                session is None
                or user is None
                or session.user_id != user.id
                or session.revoked_at is not None
                or session.rotated_at is not None
                or session.expires_at <= self._now()
                or user.deleted_at is not None
                or user.status in {"suspended", "deleted", "rejected"}
            ):
                raise _invalid_credentials()
            roles = list(
                (
                    await uow.session.execute(
                        select(UserRoleAssignment).where(UserRoleAssignment.user_id == user.id)
                    )
                ).scalars()
            )
            session.last_activity_at = self._now()
            return user, session, roles
        raise AssertionError("unreachable authentication transaction exit")

    async def refresh(
        self,
        refresh_token: str,
        *,
        device: str | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, str]:
        token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
        now = self._now()
        # The rotation transaction is intentionally committed even on detected replay.
        replay = False
        result: dict[str, str] | None = None
        async with UnitOfWork(self.sessionmaker) as uow:
            old = (
                await uow.session.execute(
                    select(AuthSession)
                    .where(AuthSession.token_hash == token_hash)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if old is None or old.expires_at <= now:
                raise _invalid_credentials()
            if old.rotated_at is not None:
                await uow.session.execute(
                    update(AuthSession)
                    .where(AuthSession.family_id == old.family_id, AuthSession.revoked_at.is_(None))
                    .values(revoked_at=now, revoke_reason="refresh_replay")
                )
                replay = True
            elif old.revoked_at is not None:
                raise _invalid_credentials()
            else:
                user = (
                    await uow.session.execute(
                        select(User).where(User.id == old.user_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if (
                    user is None
                    or user.deleted_at is not None
                    or user.status in {"suspended", "deleted", "rejected"}
                ):
                    raise _invalid_credentials()
                old.rotated_at = now
                roles = list(
                    (
                        await uow.session.execute(
                            select(UserRoleAssignment.role).where(
                                UserRoleAssignment.user_id == user.id
                            )
                        )
                    ).scalars()
                )
                refresh_new = new_refresh_token()
                successor = AuthSession(
                    user_id=user.id,
                    family_id=old.family_id,
                    token_hash=hashlib.sha256(refresh_new.encode()).hexdigest(),
                    device_label=old.device_label,
                    ip_hash=old.ip_hash,
                    user_agent=old.user_agent,
                    auth_method=old.auth_method,
                    issued_at=now,
                    expires_at=now + dt.timedelta(days=self.settings.refresh_ttl_days),
                )
                uow.session.raw.add(successor)
                await uow.session.flush()
                access = issue_access(
                    self.settings, user_id=user.id, session_id=successor.id, roles=roles, now=now
                )
                result = {
                    "access_token": access,
                    "refresh_token": refresh_new,
                    "token_type": "Bearer",
                    "expires_in": str(self.settings.access_ttl_seconds),
                }
        if replay or result is None:
            raise _invalid_credentials()
        return result

    async def revoke_family(self, user_id: uuid.UUID, family_id: uuid.UUID | None = None) -> None:
        now = self._now()
        async with UnitOfWork(self.sessionmaker) as uow:
            statement = update(AuthSession).where(
                AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None)
            )
            if family_id:
                statement = statement.where(AuthSession.family_id == family_id)
            await uow.session.execute(statement.values(revoked_at=now, revoke_reason="logout"))

    async def sessions(self, user_id: uuid.UUID) -> list[dict[str, Any]]:
        async with UnitOfWork(self.sessionmaker) as uow:
            rows = (
                (
                    await uow.session.execute(
                        select(AuthSession)
                        .where(AuthSession.user_id == user_id)
                        .order_by(AuthSession.issued_at.desc())
                    )
                )
                .scalars()
                .all()
            )
            newest: dict[uuid.UUID, AuthSession] = {}
            for row in rows:
                newest.setdefault(row.family_id, row)
            return [
                {
                    "id": str(row.family_id),
                    "issued_at": row.issued_at.isoformat(),
                    "expires_at": row.expires_at.isoformat(),
                    "last_activity_at": row.last_activity_at.isoformat()
                    if row.last_activity_at
                    else None,
                    "device_label": row.device_label,
                    "revoked": any(
                        r.family_id == row.family_id and r.revoked_at is not None for r in rows
                    ),
                }
                for row in newest.values()
            ]
        raise AssertionError("unreachable session listing transaction exit")

    async def set_pin(self, user_id: uuid.UUID, pin: str) -> None:
        length = await self.settings_service.get_fresh("PIN_LENGTH")
        if not pin.isascii() or not pin.isdigit() or len(pin) != length:
            raise Conflict(details={"reason": "pin_policy"})
        async with self._pin_slots:
            pin_hash = await asyncio.to_thread(hash_password, pin)
        async with UnitOfWork(self.sessionmaker) as uow:
            user = (
                await uow.session.execute(select(User).where(User.id == user_id).with_for_update())
            ).scalar_one_or_none()
            if user is None or user.deleted_at is not None:
                raise _invalid_credentials()
            user.pin_hash = pin_hash
            user.pin_failed_count = 0
            user.pin_locked_until = None
            await uow.session.execute(
                update(AuthSession)
                .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
                .values(revoked_at=self._now(), revoke_reason="pin_changed")
            )

    async def reset_pin_with_otp(self, *, phone: str, challenge: str, code: str, pin: str) -> None:
        phone = self._normalize(phone)
        max_attempts = await self.settings_service.get_fresh("OTP_MAX_ATTEMPTS")
        if not await self.otp.verify(
            phone=phone,
            purpose="pin_reset",
            challenge=challenge,
            code=code,
            max_attempts=max_attempts,
        ):
            raise _invalid_credentials()
        length = await self.settings_service.get_fresh("PIN_LENGTH")
        if not pin.isascii() or not pin.isdigit() or len(pin) != length:
            raise Conflict(details={"reason": "pin_policy"})
        async with self._pin_slots:
            encoded = await asyncio.to_thread(hash_password, pin)
        async with UnitOfWork(self.sessionmaker) as uow:
            user = (
                await uow.session.execute(
                    select(User).where(User.phone_e164 == phone).with_for_update()
                )
            ).scalar_one_or_none()
            if user is None or user.deleted_at is not None:
                raise _invalid_credentials()
            user.pin_hash = encoded
            user.pin_failed_count = 0
            user.pin_locked_until = None
            await uow.session.execute(
                update(AuthSession)
                .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
                .values(revoked_at=self._now(), revoke_reason="pin_reset")
            )

    async def pin_login(
        self, phone: str, pin: str, *, device: str | None, ip: str | None, user_agent: str | None
    ) -> dict[str, Any]:
        phone = self._normalize(phone)
        max_failures = await self.settings_service.get_fresh("PIN_MAX_FAILURES")
        lockout_seconds = await self.settings_service.get_fresh("PIN_LOCKOUT_SECONDS")
        async with UnitOfWork(self.sessionmaker) as uow:
            row = (
                await uow.session.execute(select(User).where(User.phone_e164 == phone))
            ).scalar_one_or_none()
            stored = row.pin_hash if row else None
            locked_until = row.pin_locked_until if row else None
        now = self._now()
        async with self._pin_slots:
            if stored:
                verified = await asyncio.to_thread(verify_password, pin, stored)
            else:
                # Bounded equivalent KDF work for unknown account enumeration resistance.
                await asyncio.to_thread(hash_password, "000000")
                verified = False
        outcome: dict[str, Any] | None = None
        failed = False
        async with UnitOfWork(self.sessionmaker) as uow:
            current = (
                await uow.session.execute(
                    select(User).where(User.phone_e164 == phone).with_for_update()
                )
            ).scalar_one_or_none()
            if (
                current is None
                or current.pin_hash != stored
                or current.pin_locked_until != locked_until
                or current.deleted_at is not None
                or current.status in {"suspended", "deleted", "rejected"}
                or (locked_until is not None and locked_until > now)
            ):
                failed = True
            elif not verified:
                current.pin_failed_count += 1
                if current.pin_failed_count >= max_failures:
                    current.pin_failed_count = 0
                    current.pin_locked_until = now + dt.timedelta(seconds=lockout_seconds)
                failed = True
            else:
                current.pin_failed_count = 0
                current.pin_locked_until = None
                role_rows = list(
                    (
                        await uow.session.execute(
                            select(UserRoleAssignment).where(
                                UserRoleAssignment.user_id == current.id
                            )
                        )
                    ).scalars()
                )
                outcome = {
                    "user_id": str(current.id),
                    "status": current.status,
                    "roles": [
                        {"role": role.role, "status": role.role_status} for role in role_rows
                    ],
                    **await self._new_session(
                        uow,
                        current,
                        [role.role for role in role_rows],
                        device=device,
                        ip=ip,
                        user_agent=user_agent,
                        auth_method="pin",
                    ),
                }
        if failed:
            raise _invalid_credentials()
        return outcome or {}


__all__ = ["AuthService"]
