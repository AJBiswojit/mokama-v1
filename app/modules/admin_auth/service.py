"""Administrator two-factor authentication and authoritative session lifecycle."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import cast

import pyotp
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import Settings
from app.core.errors import Forbidden, NotFound, ServiceUnavailable, Unauthorized
from app.core.identity_crypto import IdentityCipher
from app.core.security import (
    constant_time_compare,
    generate_token,
    hash_password,
    sha256_hex,
    verify_password,
)
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.identity import AdminSession, AdminUser
from app.modules.admin_auth import repository as repo
from app.modules.admin_auth.audit import audit
from app.modules.admin_auth.credentials import (
    DUMMY_HASH,
    HashSlots,
    accepted_step,
    validate_password,
)
from app.modules.admin_auth.permissions import SELF, require
from app.modules.auth.tokens import decode_domain_access, issue_domain_access, new_refresh_token

ISSUER, AUDIENCE, PURPOSE = "mokama-admin-auth", "mokama-admin", "admin-access"
ACCESS_SECONDS = 900
IDLE = dt.timedelta(minutes=30)
FAMILY = dt.timedelta(days=30)
RECENT = dt.timedelta(minutes=5)
CHALLENGE_SECONDS = 300
FAILURES = 5
LOCKOUT = dt.timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class Principal:
    actor: uuid.UUID
    session: uuid.UUID


def live(row: AdminSession, now: dt.datetime) -> bool:
    return (
        row.revoked_at is None
        and row.rotated_at is None
        and row.expires_at > now
        and row.last_activity_at is not None
        and row.last_activity_at + IDLE > now
    )


def enabled(admin: AdminUser, now: dt.datetime) -> bool:
    return admin.status == "active" and (admin.locked_until is None or admin.locked_until <= now)


def failed(admin: AdminUser, now: dt.datetime) -> None:
    if admin.locked_until is not None and admin.locked_until <= now:
        admin.failed_login_count = 0
        admin.locked_until = None
    admin.failed_login_count += 1
    if admin.failed_login_count >= FAILURES:
        admin.locked_until = now + LOCKOUT
        admin.challenges = {}


class AdminAuth:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        clock: Clock,
        hashing: HashSlots,
    ) -> None:
        self.sessions, self.settings, self.clock, self.hashing = sessions, settings, clock, hashing
        self.cipher = IdentityCipher(settings.identity_encryption_keys)

    def parse(self, token: str) -> Principal:
        claims = decode_domain_access(
            self.settings.admin_jwt_secrets, token, self.clock.now(), ISSUER, AUDIENCE, PURPOSE
        )
        return Principal(uuid.UUID(claims["sub"]), uuid.UUID(claims["sid"]))

    async def authorize(
        self,
        session: TransactionSession,
        principal: Principal,
        permission: str = SELF,
        *,
        recent: bool = False,
    ) -> tuple[AdminUser, AdminSession]:
        admin = await repo.account(session, principal.actor)
        row = await repo.session_by_id(session, principal.session)
        now = self.clock.now()
        if (
            admin is None
            or admin.status != "active"
            or not admin.totp_enabled
            or row is None
            or row.admin_id != admin.id
            or not live(row, now)
        ):
            raise Unauthorized()
        require(admin.role, permission)
        if recent and (
            row.recent_totp_at is None
            or row.recent_totp_at > now
            or row.recent_totp_at + RECENT <= now
        ):
            raise Forbidden(details={"reason": "recent_totp_required"})
        row.last_activity_at = now
        return admin, row

    async def login(self, email: str, credential: str) -> dict[str, str | int]:
        if not self.settings.admin_jwt_secrets:
            raise ServiceUnavailable()
        async with UnitOfWork(self.sessions) as uow:
            candidate = await repo.by_email(uow.session, email)
        candidate_ok = candidate is not None and enabled(candidate, self.clock.now())
        has_password = candidate is not None and candidate.bootstrap_hash is None
        stored = (
            candidate.password_hash
            if candidate is not None and candidate_ok and has_password
            else DUMMY_HASH
        )
        verified = await self.hashing.run(verify_password, credential, stored)
        result: dict[str, str | int] | None = None
        if candidate is not None:
            async with UnitOfWork(self.sessions) as uow:
                admin = await repo.account(uow.session, candidate.id)
                now = self.clock.now()
                if (
                    admin is not None
                    and candidate_ok
                    and enabled(admin, now)
                    and admin.credential_generation == candidate.credential_generation
                ):
                    bootstrap = admin.bootstrap_hash is not None
                    valid = (
                        (
                            admin.bootstrap_expires_at is not None
                            and admin.bootstrap_expires_at > now
                            and constant_time_compare(
                                admin.bootstrap_hash or "", sha256_hex(credential)
                            )
                        )
                        if bootstrap
                        else verified and admin.password_hash == stored
                    )
                    if valid:
                        token = generate_token()
                        digest = sha256_hex(token)
                        expires = int(now.timestamp()) + CHALLENGE_SECONDS
                        if bootstrap and admin.bootstrap_expires_at is not None:
                            expires = min(expires, int(admin.bootstrap_expires_at.timestamp()))
                            # Exchange the bootstrap credential once.
                            admin.bootstrap_expires_at = now
                        purpose = "login" if admin.totp_enabled and not bootstrap else "enroll"
                        active = {
                            k: v
                            for k, v in admin.challenges.items()
                            if int(cast(int, v["expires"])) > int(now.timestamp())
                        }
                        active = dict(
                            sorted(active.items(), key=lambda item: cast(int, item[1]["expires"]))[
                                -7:
                            ]
                        )
                        active[digest] = {
                            "generation": admin.credential_generation,
                            "expires": expires,
                            "attempts": 0,
                            "purpose": purpose,
                        }
                        admin.challenges = active
                        audit(
                            uow.session,
                            actor=admin.id,
                            action="admin.login_challenge",
                            entity="admin_user",
                            target=admin.id,
                            now=now,
                        )
                        result = {
                            "challenge_id": f"{admin.id}.{token}",
                            "expires_at": expires,
                            "next_step": purpose,
                            "password_required": int(bootstrap),
                        }
                    else:
                        failed(admin, now)
                        audit(
                            uow.session,
                            actor=admin.id,
                            action="admin.login_failed",
                            entity="admin_user",
                            target=admin.id,
                            now=now,
                        )
        if result is None:
            raise Unauthorized()
        return result

    @staticmethod
    def split_challenge(challenge: str) -> tuple[uuid.UUID, str]:
        try:
            admin, token = challenge.split(".", 1)
            if len(token) != 43:
                raise ValueError
            return uuid.UUID(admin), sha256_hex(token)
        except ValueError as exc:
            raise Unauthorized() from exc

    async def _challenge(
        self, session: TransactionSession, challenge: str, purpose: str
    ) -> tuple[AdminUser, str, dict[str, object]]:
        actor, digest = self.split_challenge(challenge)
        admin = await repo.account(session, actor)
        now = self.clock.now()
        if admin is None or not enabled(admin, now):
            raise Unauthorized()
        record = admin.challenges.get(digest)
        if (
            not record
            or record["purpose"] != purpose
            or record["generation"] != admin.credential_generation
            or cast(int, record["expires"]) <= int(now.timestamp())
            or cast(int, record["attempts"]) >= FAILURES
        ):
            raise Unauthorized()
        return admin, digest, record

    async def setup(self, challenge: str) -> dict[str, str | int]:
        async with UnitOfWork(self.sessions) as uow:
            admin, digest, record = await self._challenge(uow.session, challenge, "enroll")
            context = f"admin-enroll:{admin.id}:{digest}"
            if "secret" in record:
                secret = self.cipher.decrypt(cast(str, record["secret"]), context)
            else:
                secret = pyotp.random_base32()
                admin.challenges = {
                    **admin.challenges,
                    digest: {**record, "secret": self.cipher.encrypt(secret, context)},
                }
            audit(
                uow.session,
                actor=admin.id,
                action="admin.mfa_setup",
                entity="admin_user",
                target=admin.id,
                now=self.clock.now(),
            )
            return {
                "provisioning_uri": pyotp.TOTP(secret).provisioning_uri(
                    admin.email, issuer_name="MoKama Admin"
                ),
                "expires_at": cast(int, record["expires"]),
            }

        raise AssertionError("unit of work suppressed a result")

    async def _issue(
        self,
        session: TransactionSession,
        admin: AdminUser,
        now: dt.datetime,
        prior: AdminSession | None = None,
    ) -> dict[str, str | int]:
        refresh = new_refresh_token()
        row = AdminSession(
            id=uuid.uuid4(),
            admin_id=admin.id,
            token_hash=sha256_hex(refresh),
            family_id=prior.family_id if prior else uuid.uuid4(),
            issued_at=now,
            expires_at=prior.expires_at if prior else now + FAMILY,
            last_activity_at=now,
        )
        session.raw.add(row)
        ttl = min(ACCESS_SECONDS, max(1, int((row.expires_at - now).total_seconds())))
        access = issue_domain_access(
            self.settings.admin_jwt_secrets, admin.id, row.id, now, ISSUER, AUDIENCE, PURPOSE, ttl
        )
        return {
            "access_token": access,
            "refresh_token": refresh,
            "expires_in": ttl,
            "token_type": "Bearer",
        }

    async def verify_factor(
        self,
        challenge: str,
        code: str,
        *,
        enroll: bool = False,
        backup: bool = False,
        password: str | None = None,
    ) -> dict[str, object]:
        purpose = "enroll" if enroll else "login"
        prepared = None
        if enroll and password is not None:
            async with UnitOfWork(self.sessions) as uow:
                await self._challenge(uow.session, challenge, purpose)
            validate_password(password)
            prepared = await self.hashing.run(hash_password, password)
        result: dict[str, object] | None = None
        async with UnitOfWork(self.sessions) as uow:
            admin, digest, record = await self._challenge(uow.session, challenge, purpose)
            now = self.clock.now()
            revealed: list[str] = []
            step = None
            secret = None
            valid = False
            if enroll:
                if "secret" in record and (admin.bootstrap_hash is not None) == (
                    prepared is not None
                ):
                    secret = self.cipher.decrypt(
                        cast(str, record["secret"]), f"admin-enroll:{admin.id}:{digest}"
                    )
                    step = accepted_step(secret, code, now, None)
                    valid = step is not None
            elif backup:
                presented = sha256_hex(code)
                hashes = admin.backup_codes_hash or []
                remaining = [item for item in hashes if not constant_time_compare(item, presented)]
                valid = len(remaining) < len(hashes)
                if valid:
                    admin.backup_codes_hash = remaining
            elif admin.totp_secret_encrypted:
                secret = self.cipher.decrypt(admin.totp_secret_encrypted, f"admin-totp:{admin.id}")
                step = accepted_step(secret, code, now, admin.last_totp_step)
                valid = step is not None
            if not valid:
                admin.challenges = {
                    **admin.challenges,
                    digest: {**record, "attempts": cast(int, record["attempts"]) + 1},
                }
                failed(admin, now)
                audit(
                    uow.session,
                    actor=admin.id,
                    action="admin.factor_failed",
                    entity="admin_user",
                    target=admin.id,
                    now=now,
                )
            else:
                admin.challenges = {
                    key: val for key, val in admin.challenges.items() if key != digest
                }
                if step is not None:
                    admin.last_totp_step = step
                if enroll and secret is not None:
                    admin.totp_secret_encrypted = self.cipher.encrypt(
                        secret, f"admin-totp:{admin.id}"
                    )
                    admin.totp_enabled = True
                    admin.challenges = {}
                    admin.credential_generation += 1
                    if prepared is not None:
                        admin.password_hash = prepared
                        admin.bootstrap_hash = None
                        admin.bootstrap_expires_at = None
                    revealed = [generate_token(16) for _ in range(10)]
                    admin.backup_codes_hash = [sha256_hex(item) for item in revealed]
                admin.failed_login_count = 0
                admin.locked_until = None
                admin.last_login_at = now
                result = {**await self._issue(uow.session, admin, now)}
                if revealed:
                    result["backup_codes"] = revealed
                audit(
                    uow.session,
                    actor=admin.id,
                    action="admin.mfa_enrolled" if enroll else "admin.login",
                    entity="admin_user",
                    target=admin.id,
                    now=now,
                )
        if result is None:
            raise Unauthorized()
        return result

    async def refresh(self, token: str) -> dict[str, str | int]:
        result = None
        async with UnitOfWork(self.sessions) as uow:
            candidate = await repo.session_by_hash(uow.session, sha256_hex(token))
            if candidate is None:
                raise Unauthorized()
            admin = await repo.account(uow.session, candidate.admin_id)
            # Refresh the already-loaded identity after waiting on the account lock.
            await uow.session.raw.refresh(candidate, with_for_update=True)
            now = self.clock.now()
            if candidate.rotated_at is not None and candidate.expires_at > now:
                await repo.revoke(
                    uow.session, candidate.admin_id, now, "refresh_replay", candidate.family_id
                )
                audit(
                    uow.session,
                    actor=candidate.admin_id,
                    action="admin.refresh_replay",
                    entity="admin_session",
                    target=candidate.id,
                    now=now,
                )
            elif (
                admin is not None
                and admin.status == "active"
                and admin.totp_enabled
                and live(candidate, now)
            ):
                candidate.rotated_at = now
                result = await self._issue(uow.session, admin, now, candidate)
                audit(
                    uow.session,
                    actor=admin.id,
                    action="admin.refresh",
                    entity="admin_session",
                    target=candidate.id,
                    now=now,
                )
        if result is None:
            raise Unauthorized()
        return result

    async def sessions_for(self, principal: Principal) -> list[dict[str, str]]:
        async with UnitOfWork(self.sessions) as uow:
            admin, source = await self.authorize(uow.session, principal)
            now = self.clock.now()
            rows = await repo.live_sessions(uow.session, admin.id, now, IDLE)
            audit(
                uow.session,
                actor=admin.id,
                action="admin.sessions_read",
                entity="admin_session",
                target=source.id,
                now=now,
            )
            return [
                {
                    "id": str(row.id),
                    "issued_at": row.issued_at.isoformat(),
                    "expires_at": row.expires_at.isoformat(),
                }
                for row in rows
            ]

        raise AssertionError("unit of work suppressed a result")

    async def logout(
        self, principal: Principal, *, target: uuid.UUID | None = None, all_sessions: bool = False
    ) -> None:
        async with UnitOfWork(self.sessions) as uow:
            admin, source = await self.authorize(uow.session, principal)
            now = self.clock.now()
            if target is not None:
                row = await repo.session_by_id(uow.session, target)
                if row is None or row.admin_id != admin.id:
                    raise NotFound()
                source = row
            await repo.revoke(
                uow.session, admin.id, now, "logout", None if all_sessions else source.family_id
            )
            audit(
                uow.session,
                actor=admin.id,
                action="admin.logout_all" if all_sessions else "admin.logout",
                entity="admin_session",
                target=source.id,
                now=now,
            )

    async def reauth(self, principal: Principal, password: str, code: str) -> None:
        async with UnitOfWork(self.sessions) as uow:
            prior, _ = await self.authorize(uow.session, principal)
        now = self.clock.now()
        verified = await self.hashing.run(
            verify_password, password, prior.password_hash if enabled(prior, now) else DUMMY_HASH
        )
        valid = False
        async with UnitOfWork(self.sessions) as uow:
            admin, row = await self.authorize(uow.session, principal)
            now = self.clock.now()
            if (
                enabled(admin, now)
                and admin.credential_generation == prior.credential_generation
                and admin.totp_secret_encrypted
            ):
                secret = self.cipher.decrypt(admin.totp_secret_encrypted, f"admin-totp:{admin.id}")
                step = accepted_step(secret, code, now, admin.last_totp_step) if verified else None
                if step is None:
                    failed(admin, now)
                else:
                    valid = True
                    admin.last_totp_step = step
                    admin.failed_login_count = 0
                    admin.locked_until = None
                    row.recent_totp_at = now
                audit(
                    uow.session,
                    actor=admin.id,
                    action="admin.reauth" if valid else "admin.reauth_failed",
                    entity="admin_session",
                    target=row.id,
                    now=now,
                )
        if not valid:
            raise Unauthorized()

    async def change_password(self, principal: Principal, password: str) -> None:
        async with UnitOfWork(self.sessions) as uow:
            await self.authorize(uow.session, principal, recent=True)
        validate_password(password)
        hashed = await self.hashing.run(hash_password, password)
        async with UnitOfWork(self.sessions) as uow:
            await repo.lock_admin_changes(uow.session)
            admin, _ = await self.authorize(uow.session, principal, recent=True)
            admin.password_hash = hashed
            await self.invalidate(uow.session, admin, "password_changed")
            audit(
                uow.session,
                actor=admin.id,
                action="admin.password_change",
                entity="admin_user",
                target=admin.id,
                now=self.clock.now(),
            )

    async def invalidate(self, session: TransactionSession, admin: AdminUser, reason: str) -> None:
        admin.credential_generation += 1
        admin.challenges = {}
        await repo.revoke(session, admin.id, self.clock.now(), reason)
        await repo.expire_approvals(session, admin.id)
