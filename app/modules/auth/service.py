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
from app.db.models.identity import (
    AuthSession,
    Consent,
    EmployerProfile,
    User,
    UserRoleAssignment,
    WorkerProfile,
)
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
        restricted: bool = False,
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
            restricted=restricted,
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
        language: str = "en",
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
                        "rejected",
                    }:
                        raise _invalid_credentials()
                    # OD-8 (E-10): a suspended, phone-verified account may
                    # freshly authenticate — but only into a restricted
                    # session (see _authenticate_access). Suspension revokes
                    # every prior session, so without this path restricted
                    # wage/dispute access would be unreachable in practice.
                    if user.status == "suspended" and user.phone_verified_at is None:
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
                await self._ensure_role_placeholders(
                    uow, user_id=user.id, role_rows=role_rows, language=language, ip=ip
                )
                tokens = await self._new_session(
                    uow,
                    user,
                    [r.role for r in role_rows],
                    device=device,
                    ip=ip,
                    user_agent=user_agent,
                    restricted=user.status == "suspended",
                )
                return {
                    "user_id": str(user.id),
                    "status": user.status,
                    "roles": [{"role": r.role, "status": r.role_status} for r in role_rows],
                    **tokens,
                }
        except IntegrityError as exc:
            # Only the phone identity uniqueness race is a registration conflict.
            # Other integrity failures (or database faults) must remain server
            # errors; the already-consumed OTP is deliberately never restored.
            original = exc.orig
            sqlstate = getattr(original, "sqlstate", None)
            constraint = getattr(original, "constraint_name", None)
            if sqlstate == "23505" and constraint == "uq_users_phone_e164":
                raise Conflict(details={"reason": "registration_conflict"}) from exc
            raise
        raise AssertionError("unreachable authentication transaction exit")

    async def _ensure_role_placeholders(
        self,
        uow: UnitOfWork,
        *,
        user_id: uuid.UUID,
        role_rows: list[UserRoleAssignment],
        language: str,
        ip: str | None,
    ) -> None:
        """Create empty role profiles and explicitly unaccepted consent placeholders."""
        role_values = {row.role for row in role_rows}
        if "worker" in role_values:
            exists = await uow.session.execute(
                select(WorkerProfile.id).where(WorkerProfile.user_id == user_id)
            )
            if exists.scalar_one_or_none() is None:
                uow.session.raw.add(WorkerProfile(user_id=user_id))
        if "employer" in role_values:
            exists = await uow.session.execute(
                select(EmployerProfile.id).where(EmployerProfile.user_id == user_id)
            )
            if exists.scalar_one_or_none() is None:
                uow.session.raw.add(EmployerProfile(user_id=user_id, employer_type=None))
        current = (
            await uow.session.execute(
                select(Consent.consent_type, Consent.role).where(Consent.user_id == user_id)
            )
        ).all()
        existing = {(str(consent_type), str(role)) for consent_type, role in current}
        ip_hash = hmac_sha256(self.settings.otp_hmac_secret.get_secret_value(), ip) if ip else None
        for role in role_values:
            for consent_type in ("terms", "privacy_notice"):
                if (consent_type, role) not in existing:
                    uow.session.raw.add(
                        Consent(
                            user_id=user_id,
                            role=role,
                            consent_type=consent_type,
                            version="pending",
                            language=language,
                            granted=False,
                            granted_at=None,
                            ip_hash=ip_hash,
                        )
                    )
        await uow.session.flush()

    @staticmethod
    def _normalize(phone: str) -> str:
        from app.modules.auth.otp import normalize_phone

        return normalize_phone(phone)

    async def authenticate_access(
        self, token: str
    ) -> tuple[User, AuthSession, list[UserRoleAssignment]]:
        return await self._authenticate_access(token, suspended_ok=False)

    async def authenticate_restricted_access(
        self, token: str
    ) -> tuple[User, AuthSession, list[UserRoleAssignment]]:
        """Prompt 17 OD-8 restricted access for suspended accounts.

        Identical session, expiry, revocation and deletion checks to
        :meth:`authenticate_access`; the *only* relaxation is that an
        account-level ``suspended`` status does not by itself reject. A
        suspended user must still be phone-verified, so the restricted path
        never bypasses verification, revocation, expiry or row locks. This
        entry point is wired only into the narrow dispute/wage routes;
        booking, discovery, matching and work activation keep using
        :meth:`authenticate_access` unchanged.
        """
        return await self._authenticate_access(token, suspended_ok=True)

    async def _authenticate_access(
        self, token: str, *, suspended_ok: bool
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
                or user.status in {"deleted", "rejected"}
                or (user.status == "suspended" and not suspended_ok)
                or (user.status == "suspended" and user.phone_verified_at is None)
                # OD-8: a restricted session stays restricted even after the
                # account is restored; only a fresh ordinary login (which
                # mints restricted=False) regains full privileges.
                or (session.restricted and not suspended_ok)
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
                    or user.status in {"deleted", "rejected"}
                    # Prompt 17 OD-8: a suspended, phone-verified account may
                    # rotate its refresh token so restricted access survives
                    # access-token expiry. The issued token gains no
                    # privilege: the normal dependency still rejects
                    # suspended users; only RestrictedCurrent accepts it.
                    or (user.status == "suspended" and user.phone_verified_at is None)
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
                    restricted=old.restricted,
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

    async def set_pin(self, user_id: uuid.UUID, session_id: uuid.UUID, pin: str) -> None:
        length = await self.settings_service.get_fresh("PIN_LENGTH")
        if not pin.isascii() or not pin.isdigit() or len(pin) != length:
            raise Conflict(details={"reason": "pin_policy"})
        async with self._pin_slots:
            pin_hash = await asyncio.to_thread(hash_password, pin)
        async with UnitOfWork(self.sessionmaker) as uow:
            current_session = (
                await uow.session.execute(
                    select(AuthSession)
                    .where(AuthSession.id == session_id, AuthSession.user_id == user_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            now = self._now()
            if (
                current_session is None
                or current_session.auth_method != "otp"
                or current_session.revoked_at is not None
                or current_session.expires_at <= now
                or (now - current_session.issued_at).total_seconds() > 600
            ):
                raise Unauthorized(details={"reason": "recent_otp_authentication_required"})
            user = (
                await uow.session.execute(select(User).where(User.id == user_id).with_for_update())
            ).scalar_one_or_none()
            if (
                user is None
                or user.deleted_at is not None
                or user.status in {"suspended", "deleted", "rejected"}
            ):
                raise _invalid_credentials()
            user.pin_hash = pin_hash
            user.pin_failed_count = 0
            user.pin_locked_until = None
            user.pin_recovery_required = False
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
            user.pin_recovery_required = False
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
            recovery_required = row.pin_recovery_required if row else False
        now = self._now()
        async with self._pin_slots:
            if stored and not recovery_required and (locked_until is None or locked_until <= now):
                verified = await asyncio.to_thread(verify_password, pin, stored)
            else:
                # Same bounded KDF class for unknown, cooling-down and OTP-required
                # states; never verify a credential after the security gate closes.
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
                or current.pin_recovery_required != recovery_required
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
                    current.pin_recovery_required = True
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
