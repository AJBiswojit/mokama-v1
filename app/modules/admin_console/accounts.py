"""Audited administrator provisioning and account lifecycle."""

from __future__ import annotations

import datetime as dt
import uuid
from base64 import b32decode, b64decode
from typing import Any

from argon2 import Type, extract_parameters
from argon2.exceptions import InvalidHashError

from app.core.errors import Conflict, Forbidden, NotFound, ServiceUnavailable
from app.core.security import generate_token, sha256_hex
from app.core.uow import UnitOfWork
from app.db.models.identity import AdminUser
from app.modules.admin_auth import repository as repo
from app.modules.admin_auth.audit import audit
from app.modules.admin_auth.credentials import DUMMY_HASH
from app.modules.admin_auth.permissions import ACCOUNTS
from app.modules.admin_auth.service import AdminAuth, Principal, enabled
from app.modules.admin_console import approvals


def metadata(admin: AdminUser) -> dict[str, Any]:
    return {
        "id": str(admin.id),
        "email": admin.email,
        "full_name": admin.full_name,
        "role": admin.role,
        "status": admin.status,
        "mfa_enrolled": admin.totp_enabled,
    }


class Accounts:
    def __init__(self, auth: AdminAuth) -> None:
        self.auth = auth

    def _usable_super_admin(self, admin: AdminUser, now: dt.datetime) -> bool:
        """Check stored credential viability without performing Argon2 under the lock."""
        if not (
            self.auth.settings.admin_jwt_secrets
            and admin.role == "super_admin"
            and enabled(admin, now)
            and admin.totp_enabled
            and admin.totp_secret_encrypted
            and admin.bootstrap_hash is None
            and admin.password_hash != DUMMY_HASH
        ):
            return False
        try:
            params = extract_parameters(admin.password_hash)
            if (
                params.type is not Type.ID
                or params.version != 19
                or params.parallelism < 1
                or params.time_cost < 1
                or params.memory_cost < 8 * params.parallelism
            ):
                return False
            for part, minimum in zip(admin.password_hash.split("$")[-2:], (8, 4), strict=True):
                if len(b64decode(part + "=" * (-len(part) % 4), validate=True)) < minimum:
                    return False
            secret = self.auth.cipher.decrypt(admin.totp_secret_encrypted, f"admin-totp:{admin.id}")
            return len(b32decode(secret + "=" * (-len(secret) % 8), casefold=True)) >= 20
        except (InvalidHashError, ValueError, ServiceUnavailable):
            return False

    async def read(self, principal: Principal, admin_id: uuid.UUID | None) -> list[dict[str, Any]]:
        async with UnitOfWork(self.auth.sessions) as uow:
            actor, _ = await self.auth.authorize(uow.session, principal, ACCOUNTS)
            if admin_id is None:
                rows = await repo.admins(uow.session)
            else:
                row = await repo.account(uow.session, admin_id)
                if row is None:
                    raise NotFound()
                rows = [row]
            audit(
                uow.session,
                actor=actor.id,
                action="admin.accounts_read",
                entity="admin_user",
                target=admin_id or actor.id,
                now=self.auth.clock.now(),
            )
            return [metadata(row) for row in rows]
        raise AssertionError("unit of work suppressed a result")

    async def provision(
        self, principal: Principal, email: str, name: str, role: str, reason: str
    ) -> dict[str, Any]:
        if role != "support":
            raise Forbidden()
        async with UnitOfWork(self.auth.sessions) as uow:
            await repo.lock_admin_changes(uow.session)
            actor, _ = await self.auth.authorize(uow.session, principal, ACCOUNTS, recent=True)
            if await repo.by_email(uow.session, email):
                raise Conflict()
            token = generate_token()
            now = self.auth.clock.now()
            expires = now + dt.timedelta(minutes=30)
            row = await repo.provision(
                uow.session,
                email=email,
                name=name,
                role=role,
                password_hash=DUMMY_HASH,
                bootstrap_hash=sha256_hex(token),
                expires=expires,
            )
            audit(
                uow.session,
                actor=actor.id,
                action="admin.provision",
                entity="admin_user",
                target=row.id,
                now=now,
                reason=reason,
                after={"role": role},
            )
            await uow.session.flush()
            return {
                **metadata(row),
                "bootstrap_credential": token,
                "bootstrap_expires_at": expires.isoformat(),
            }
        raise AssertionError("unit of work suppressed a result")

    async def update(
        self,
        principal: Principal,
        target: uuid.UUID,
        reason: str,
        *,
        status: str | None = None,
        name: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any]:
        async with UnitOfWork(self.auth.sessions) as uow:
            await repo.lock_admin_changes(uow.session)
            actor, _ = await self.auth.authorize(uow.session, principal, ACCOUNTS, recent=True)
            row = await repo.account(uow.session, target)
            if row is None:
                raise NotFound()
            if (status is not None or role is not None) and actor.id == row.id:
                raise Forbidden()
            if role == "super_admin" and row.role != role:
                raise Forbidden(details={"reason": "maker_checker_required"})
            if row.role == "support" and role == "moderator":
                raise Forbidden(details={"reason": "maker_checker_required"})
            before = {"role": row.role, "status": row.status}
            if (
                status == "disabled" or role not in (None, "super_admin")
            ) and row.role == "super_admin":
                others = await repo.admins(uow.session)
                now = self.auth.clock.now()
                if not any(
                    other.id != row.id and self._usable_super_admin(other, now) for other in others
                ):
                    raise Conflict(details={"reason": "last_usable_super_admin"})
            if name is not None:
                row.full_name = name
            if status is not None:
                row.status = status
            if role is not None:
                row.role = role
            after = {"role": row.role, "status": row.status}
            if before != after:
                await self.auth.invalidate(uow.session, row, "admin_access_changed")
            audit(
                uow.session,
                actor=actor.id,
                action="admin.account_update",
                entity="admin_user",
                target=row.id,
                now=self.auth.clock.now(),
                reason=reason,
                before=before,
                after=after,
            )
            return metadata(row)
        raise AssertionError("unit of work suppressed a result")

    async def grant(
        self,
        principal: Principal,
        target: uuid.UUID,
        role: str,
        reason: str,
        *,
        action: str,
        approval_id: uuid.UUID | None = None,
    ) -> dict[str, str]:
        if role not in ("moderator", "super_admin"):
            raise Forbidden()
        async with UnitOfWork(self.auth.sessions) as uow:
            await repo.lock_admin_changes(uow.session)
            actor, _ = await self.auth.authorize(uow.session, principal, ACCOUNTS, recent=True)
            row = await repo.account(uow.session, target)
            if row is None:
                raise NotFound()
            if row.id == actor.id:
                raise Forbidden()
            if (
                row.status != "active"
                or not row.totp_enabled
                or row.role == "super_admin"
                or row.role == role
            ):
                raise Conflict()
            payload: dict[str, object] = {
                "role": role,
                "old_role": row.role,
                "generation": row.credential_generation,
            }
            now = self.auth.clock.now()
            if action == "request":
                approval = approvals.propose(
                    uow.session,
                    operation="admin.role_grant",
                    target_type="admin_user",
                    target=target,
                    payload=payload,
                    maker=actor.id,
                    reason=reason,
                    now=now,
                )
            else:
                if approval_id is None:
                    raise NotFound()
                approval = await approvals.bound_approval(
                    uow.session,
                    approval_id,
                    operation="admin.role_grant",
                    target=target,
                    payload=payload,
                    state="approved" if action == "execute" else "pending",
                    now=now,
                )
                if action == "execute":
                    await approvals.consume(uow.session, approval, actor.id, ACCOUNTS, now)
                    row.role = role
                    await self.auth.invalidate(uow.session, row, "admin_role_granted")
                else:
                    await approvals.check(
                        uow.session, approval, actor.id, ACCOUNTS, accept=action == "approve"
                    )
            audit(
                uow.session,
                actor=actor.id,
                action=f"admin.role_grant.{action}",
                entity="admin_user",
                target=target,
                now=now,
                reason=reason,
                after={"approval_id": str(approval.id), "state": approval.state, "role": role},
            )
            return {"id": str(approval.id), "state": approval.state}
        raise AssertionError("unit of work suppressed a result")
