"""Prompt 05 account and role onboarding; all mutations are serialized on the user row."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import re
import uuid
from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.core.errors import Conflict, Forbidden, NotFound, ServiceUnavailable, ValidationFailed
from app.core.uow import UnitOfWork
from app.db.models.identity import (
    ApprovalRequest,
    Consent,
    EmployerProfile,
    File,
    ProfileChangeRequest,
    User,
    UserRoleAssignment,
    VerificationDocument,
    WorkerProfile,
    WorkerTrade,
)
from app.db.models.reference import Block, District, EmployerCategory, State, Trade
from app.db.models.trust_ops import RiskFlag
from app.modules.scheduler import service as scheduler_service
from app.modules.users import repository as repo
from app.modules.users.availability import (
    AVAILABILITY_EXPIRE,
    availability_deadline,
    effective_available,
)

_IST = ZoneInfo("Asia/Kolkata")
# These are deliberately synthetic fixtures, not approved legal content. Production
# cannot accept them; replacing them requires a reviewed, immutable notice catalogue.
_NOTICES = {
    "terms": ("terms-test-v1", "Synthetic test terms notice. Not for production."),
    "privacy_notice": ("privacy-test-v1", "Synthetic test privacy notice. Not for production."),
}


def consent_is_current(
    row: Consent | None,
    notice_type: str,
    catalogue: Mapping[str, tuple[str, str]] | None = None,
) -> bool:
    """Whether one consent row satisfies the current notice for its type.

    The single implementation of the Prompt 05 consent gate: granted, not
    withdrawn, the expected notice version, and the stored digest equal to the
    digest of the notice text that gate would have served. Later modules that
    require the same consent (Prompt 10 employer job creation, Prompt 11
    discovery) call this instead of re-deriving the rule, so the two gates
    cannot drift apart.
    """
    notices = _NOTICES if catalogue is None else catalogue
    expected = notices.get(notice_type)
    if expected is None:
        raise KeyError(f"unknown notice type: {notice_type}")
    version, content = expected
    if row is None:
        return False
    return bool(
        row.granted
        and not row.withdrawn_at
        and row.version == version
        and row.content_sha256 == hashlib.sha256(content.encode()).hexdigest()
    )


def notice_expectations() -> dict[str, tuple[str, str]]:
    """The current ``(version, content_sha256)`` per required notice type.

    The database-side consent predicates of Prompt 11 bind these exact values,
    derived from the same notice catalogue :func:`consent_is_current` enforces,
    so a bulk eligibility query and the row-level gate can never disagree.
    """
    return {
        notice_type: (version, hashlib.sha256(content.encode()).hexdigest())
        for notice_type, (version, content) in _NOTICES.items()
    }


def notice_catalogue(environment: str) -> list[dict[str, str]]:
    if environment == "prod":
        return []
    return [
        {
            "consent_type": kind,
            "version": version,
            "content": content,
            "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
            "language": "en",
            "synthetic": "true",
        }
        for kind, (version, content) in _NOTICES.items()
    ]


def profile_change_baseline(profile: object, fields: dict[str, object]) -> str:
    from app.core.idempotency import canonical_body
    from app.core.security import sha256_hex

    return sha256_hex(canonical_body({key: getattr(profile, key) for key in fields}))


def adult_eligible(dob: dt.date, today: dt.date, minimum: int = 18) -> bool:
    """Calendar birthday, not days/365; a Feb 29 birthday matures on March 1."""
    if dob > today or dob.year < 1900:
        raise ValidationFailed(details={"reason": "invalid_date_of_birth"})
    return (today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))) >= minimum


def _summary(user: User, roles: list[UserRoleAssignment]) -> dict[str, Any]:
    return {
        "id": str(user.id),
        "phone": user.phone_e164,
        "email": user.email,
        "language": user.language,
        "status": user.status,
        "adult_eligibility": user.adult_eligibility_status,
        "roles": [{"role": r.role, "status": r.role_status} for r in roles],
    }


def _profile_data(
    row: WorkerProfile | EmployerProfile, kind: str, now: dt.datetime
) -> dict[str, Any]:
    fields = (
        (
            "full_name",
            "gender",
            "photo_file_id",
            "experience_years",
            "state_id",
            "district_id",
            "block_id",
            "locality_text",
            "pincode",
            "profile_completeness",
        )
        if kind == "worker"
        else (
            "employer_type",
            "display_name",
            "contact_person_name",
            "contact_person_role",
            "category_id",
            "state_id",
            "district_id",
            "block_id",
            "pincode",
            "address_text",
        )
    )
    data = {
        field: (str(value) if isinstance(value := getattr(row, field), uuid.UUID) else value)
        for field in fields
    }
    if kind == "worker":
        worker = row
        assert isinstance(worker, WorkerProfile)
        data["is_available"] = effective_available(
            is_available=worker.is_available,
            available_updated_at=worker.available_updated_at,
            now=now,
        )
        data["available_until"] = (
            availability_deadline(worker.available_updated_at).isoformat()
            if worker.is_available and worker.available_updated_at
            else None
        )
    return data


class ProfileService:
    def __init__(self, sessions: Any, clock: Any, settings: Any, registry: Any):
        self.sessions, self.clock, self.settings, self.registry = (
            sessions,
            clock,
            settings,
            registry,
        )

    async def me(self, user_id: uuid.UUID) -> dict[str, Any]:
        async with UnitOfWork(self.sessions) as uow:
            user = await repo.account(uow.session, user_id)
            roles = list(
                (
                    await uow.session.execute(
                        select(UserRoleAssignment).where(UserRoleAssignment.user_id == user_id)
                    )
                ).scalars()
            )
            return _summary(user, roles)
        raise AssertionError("unit of work suppressed a return")

    async def update_me(
        self, user_id: uuid.UUID, language: str | None, email: str | None, fields: set[str]
    ) -> dict[str, Any]:
        async with UnitOfWork(self.sessions) as uow:
            user = await repo.account(uow.session, user_id, lock=True)
            if "language" in fields:
                if language not in {"en", "hi", "or"}:
                    raise ValidationFailed(details={"reason": "invalid_language"})
                user.language = language
            if "email" in fields:
                user.email = email
                user.email_verified_at = None
            roles = list(
                (
                    await uow.session.execute(
                        select(UserRoleAssignment).where(UserRoleAssignment.user_id == user_id)
                    )
                ).scalars()
            )
            await uow.session.flush()
            return _summary(user, roles)
        raise AssertionError("unit of work suppressed a return")

    async def add_role(self, user_id: uuid.UUID, kind: str) -> dict[str, str]:
        async with UnitOfWork(self.sessions) as uow:
            user = await repo.account(uow.session, user_id, lock=True)
            row = (
                await uow.session.execute(
                    select(UserRoleAssignment).where(
                        UserRoleAssignment.user_id == user_id, UserRoleAssignment.role == kind
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = UserRoleAssignment(user_id=user_id, role=kind, role_status="incomplete")
                uow.session.raw.add(row)
                model = WorkerProfile if kind == "worker" else EmployerProfile
                existing_profile = (
                    await uow.session.execute(select(model.id).where(model.user_id == user_id))
                ).scalar_one_or_none()
                if existing_profile is None:
                    uow.session.raw.add(model(user_id=user_id))
                for notice in ("terms", "privacy_notice"):
                    existing_notice = (
                        await uow.session.execute(
                            select(Consent.id)
                            .where(
                                Consent.user_id == user_id,
                                Consent.role == kind,
                                Consent.consent_type == notice,
                            )
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if existing_notice is None:
                        uow.session.raw.add(
                            Consent(
                                user_id=user_id,
                                role=kind,
                                consent_type=notice,
                                version="pending",
                                language=user.language,
                                granted=False,
                                granted_at=None,
                            )
                        )
                await uow.session.flush()
            return {"role": row.role, "status": row.role_status}
        raise AssertionError("unit of work suppressed a return")

    async def get_profile(self, user_id: uuid.UUID, kind: str) -> dict[str, Any]:
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id)
            await repo.role(uow.session, user_id, kind)
            row = await repo.profile(uow.session, user_id, kind)
            result = _profile_data(row, kind, self.clock.now())
            if kind == "worker":
                result["trades"] = await self._trades(uow.session, row.id)
            return result
        raise AssertionError("unit of work suppressed a return")

    @staticmethod
    async def _trades(session: Any, worker_id: uuid.UUID) -> list[dict[str, Any]]:
        rows = (
            await session.execute(select(WorkerTrade).where(WorkerTrade.worker_id == worker_id))
        ).scalars()
        return [{"trade_id": str(t.trade_id), "is_primary": t.is_primary} for t in rows]

    async def _location(self, session: Any, state_id: Any, district_id: Any, block_id: Any) -> None:
        if not any((state_id, district_id, block_id)):
            return
        if not all((state_id, district_id, block_id)):
            raise ValidationFailed(details={"reason": "location_chain_required"})
        state = (
            await session.execute(
                select(State).where(State.id == state_id, State.is_active.is_(True))
            )
        ).scalar_one_or_none()
        district = (
            await session.execute(
                select(District).where(
                    District.id == district_id,
                    District.state_id == state_id,
                    District.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        block = (
            await session.execute(
                select(Block).where(
                    Block.id == block_id,
                    Block.district_id == district_id,
                    Block.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if not all((state, district, block)):
            raise ValidationFailed(details={"reason": "invalid_location_chain"})

    async def update_profile(
        self, user_id: uuid.UUID, kind: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id, lock=True)
            role = await repo.role(uow.session, user_id, kind, lock=True)
            row = await repo.profile(uow.session, user_id, kind, lock=True)
            if role.role_status in {"suspended", "under_review"}:
                raise Conflict(details={"reason": "role_locked_for_review"})
            identity_fields = {
                "full_name",
                "display_name",
                "contact_person_name",
                "employer_type",
                "gst_number",
                "labour_licence_number",
            }
            if role.role_status == "active" and changes.keys() & identity_fields:
                raise Conflict(details={"reason": "profile_change_review_required"})
            if (
                "pincode" in changes
                and changes["pincode"] is not None
                and not re.fullmatch(r"[0-9]{6}", changes["pincode"])
            ):
                raise ValidationFailed(details={"reason": "invalid_pincode"})
            for name in ("full_name", "display_name", "contact_person_name"):
                if (
                    name in changes
                    and changes[name] is not None
                    and not 2 <= len(changes[name].strip()) <= 80
                ):
                    raise ValidationFailed(details={"reason": "invalid_name"})
            if (
                "experience_years" in changes
                and changes["experience_years"] is not None
                and not 0 <= changes["experience_years"] <= 100
            ):
                raise ValidationFailed(details={"reason": "invalid_experience"})
            if "category_id" in changes and changes["category_id"] is not None:
                cat = (
                    await uow.session.execute(
                        select(EmployerCategory).where(
                            EmployerCategory.id == changes["category_id"],
                            EmployerCategory.is_active.is_(True),
                        )
                    )
                ).scalar_one_or_none()
                if cat is None:
                    raise ValidationFailed(details={"reason": "invalid_category"})
            await self._location(
                uow.session,
                *(
                    changes.get(name, getattr(row, name))
                    for name in ("state_id", "district_id", "block_id")
                ),
            )
            if "photo_file_id" in changes and changes["photo_file_id"] is not None:
                file = (
                    await uow.session.execute(
                        select(File).where(
                            File.id == changes["photo_file_id"],
                            File.owner_user_id == user_id,
                            File.purpose == "profile_photo",
                            File.scanned_status == "clean",
                        )
                    )
                ).scalar_one_or_none()
                if file is None:
                    raise ValidationFailed(details={"reason": "invalid_photo"})
            for name, value in changes.items():
                setattr(row, name, value)
            if isinstance(row, WorkerProfile):
                user = await repo.account(uow.session, user_id)
                trade_count = (
                    await uow.session.execute(
                        select(WorkerTrade.id).where(WorkerTrade.worker_id == row.id).limit(1)
                    )
                ).scalar_one_or_none()
                self._completeness(row, user, bool(trade_count))
            await uow.session.flush()
            return _profile_data(row, kind, self.clock.now())
        raise AssertionError("unit of work suppressed a return")

    @staticmethod
    def _completeness(row: WorkerProfile, user: User, has_trade: bool) -> None:
        """Five independent 20-point steps; never used as identity proof."""
        row.profile_completeness = 20 * sum(
            (
                bool(row.full_name),
                bool(row.state_id and row.district_id and row.block_id),
                has_trade,
                row.experience_years is not None,
                user.adult_eligibility_status != "unknown",
            )
        )

    async def declare_adult(self, user_id: uuid.UUID, dob: dt.date) -> dict[str, str]:
        today = self.clock.now().astimezone(_IST).date()
        if not adult_eligible(dob, today, int(await self.registry.get_fresh("MIN_AGE_YEARS"))):
            raise ValidationFailed(details={"reason": "AGE_NOT_ELIGIBLE"})
        async with UnitOfWork(self.sessions) as uow:
            user = await repo.account(uow.session, user_id, lock=True)
            locked_role = (
                await uow.session.execute(
                    select(UserRoleAssignment.id)
                    .where(
                        UserRoleAssignment.user_id == user_id,
                        UserRoleAssignment.role_status.in_(["active", "under_review"]),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if locked_role is not None:
                raise Conflict(details={"reason": "adult_evidence_change_requires_review"})
            if user.adult_eligibility_status != "independently_verified":
                user.adult_eligibility_status = "self_declared"
                user.adult_eligibility_updated_at = self.clock.now()
            worker = (
                await uow.session.execute(
                    select(WorkerProfile).where(
                        WorkerProfile.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if worker is not None:
                has_trade = (
                    await uow.session.execute(
                        select(WorkerTrade.id)
                        .where(
                            WorkerTrade.worker_id == worker.id,
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none() is not None
                self._completeness(worker, user, has_trade)
            # An adult declaration is not independent review. No DOB stored here.
            return {"adult_eligibility": user.adult_eligibility_status}
        raise AssertionError("unit of work suppressed a return")

    async def set_trades(
        self, user_id: uuid.UUID, trades: list[uuid.UUID], primary: uuid.UUID
    ) -> list[dict[str, Any]]:
        limit = int(await self.registry.get_fresh("MAX_TRADES_PER_WORKER"))
        if (
            not trades
            or len(trades) > limit
            or len(set(trades)) != len(trades)
            or primary not in trades
        ):
            raise ValidationFailed(details={"reason": "invalid_trades"})
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id, lock=True)
            role = await repo.role(uow.session, user_id, "worker", lock=True)
            if role.role_status in {"under_review", "suspended"}:
                raise Conflict(details={"reason": "role_locked_for_review"})
            worker = await repo.profile(uow.session, user_id, "worker", lock=True)
            active = set(
                (
                    await uow.session.execute(
                        select(Trade.id).where(Trade.id.in_(trades), Trade.is_active.is_(True))
                    )
                ).scalars()
            )
            if active != set(trades):
                raise ValidationFailed(details={"reason": "inactive_trade"})
            existing = list(
                (
                    await uow.session.execute(
                        select(WorkerTrade).where(WorkerTrade.worker_id == worker.id)
                    )
                ).scalars()
            )
            # Clear primary first to respect the partial unique index during a switch.
            for item in existing:
                item.is_primary = False
            await uow.session.flush()
            for item in existing:
                if item.trade_id not in trades:
                    await uow.session.raw.delete(item)
            await uow.session.flush()
            old = {item.trade_id: item for item in existing if item.trade_id in trades}
            for trade_id in trades:
                if trade_id not in old:
                    old[trade_id] = WorkerTrade(
                        worker_id=worker.id, trade_id=trade_id, is_primary=False
                    )
                    uow.session.raw.add(old[trade_id])
            await uow.session.flush()
            old[primary].is_primary = True
            user = await repo.account(uow.session, user_id)
            assert isinstance(worker, WorkerProfile)
            self._completeness(worker, user, True)
            await uow.session.flush()
            return await self._trades(uow.session, worker.id)
        raise AssertionError("unit of work suppressed a return")

    async def availability(self, user_id: uuid.UUID, available: bool) -> dict[str, Any]:
        """Explicit authorized availability update: one new generation per call.

        Every update refreshes the ``available_updated_at`` anchor and
        establishes the next ``AVAILABILITY_EXPIRE`` generation in the same
        transaction (Prompt 11): enabling supersedes any pending expiry action,
        disabling cancels it (the flag is already current and no expiry is
        needed). Manual unavailability therefore takes effect immediately at
        read time, and an obsolete expiry action can never clear a refreshed
        generation. Nothing else refreshes availability — never profile views
        or matching activity.
        """
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id, lock=True)
            role = await repo.role(uow.session, user_id, "worker")
            if role.role_status != "active":
                raise Forbidden(details={"reason": "role_not_active"})
            row = await repo.profile(uow.session, user_id, "worker", lock=True)
            assert isinstance(row, WorkerProfile)
            now = self.clock.now()
            row.is_available = available
            row.available_updated_at = now
            deadline = availability_deadline(now)
            await self._sync_availability_expiry(
                uow, row=row, user_id=user_id, deadline=deadline, enabled=available, now=now
            )
            return {
                "is_available": available,
                "available_until": deadline.isoformat() if available else None,
            }
        raise AssertionError("unit of work suppressed a return")

    async def _sync_availability_expiry(
        self,
        uow: Any,
        *,
        row: WorkerProfile,
        user_id: uuid.UUID,
        deadline: dt.datetime,
        enabled: bool,
        now: dt.datetime,
    ) -> None:
        """Keep the ``AVAILABILITY_EXPIRE`` generation in step with the anchor.

        Durable identity ``AVAILABILITY_EXPIRE:worker_availability:{id}:v{gen}``
        is unique across all lifecycle states (D-09-01), so every refresh uses
        the next generation: supersession replaces a *pending* generation, a
        *claimed* generation is cancelled so its stale fence rejects it and the
        next generation is scheduled in the same transaction (the Prompt 10
        D-10-09 correction — never strand a refreshed generation without its
        expiry timer), and a terminal generation is simply left as history.
        """
        from sqlalchemy import select

        from app.db.models.trust_ops import ScheduledAction

        latest = (
            await uow.session.execute(
                select(ScheduledAction)
                .where(ScheduledAction.action_type == AVAILABILITY_EXPIRE)
                .where(ScheduledAction.entity_id == row.id)
                .order_by(ScheduledAction.generation.desc(), ScheduledAction.id)
                .limit(1)
                .with_for_update()
            )
        ).scalar_one_or_none()

        if not enabled:
            # Manual unavailability is already authoritative at read time; the
            # pending generation would only restate it. Cancel where a live
            # action exists and tolerate an absent/terminal one.
            if latest is not None and latest.status in {"pending", "running"}:
                with contextlib.suppress(scheduler_service.InvalidActionStateError):
                    await scheduler_service.cancel(
                        uow.session,
                        action_type=AVAILABILITY_EXPIRE,
                        entity_id=row.id,
                        reason="manual_unavailability",
                        now=now,
                    )
            return

        anchor = row.available_updated_at
        assert anchor is not None  # the refresh above just set it
        payload = {
            "worker_user_id": str(user_id),
            "worker_profile_id": str(row.id),
            "refresh_anchor": anchor.isoformat(),
            "deadline": deadline.isoformat(),
        }
        if latest is not None and latest.status == "pending":
            await scheduler_service.supersede(
                uow.session,
                action_type=AVAILABILITY_EXPIRE,
                entity_id=row.id,
                run_at=deadline,
                payload=payload,
                reason="availability_refreshed",
                now=now,
            )
            return
        if latest is not None and latest.status == "running":
            # Claimed by a worker: cancel so its fence rejects the stale claim,
            # then schedule the next generation in this same transaction.
            await scheduler_service.cancel(
                uow.session,
                action_type=AVAILABILITY_EXPIRE,
                entity_id=row.id,
                reason="availability_refreshed",
                now=now,
            )
            await uow.session.flush()
        await scheduler_service.schedule(
            uow.session,
            action_type=AVAILABILITY_EXPIRE,
            entity_type="worker_availability",
            entity_id=row.id,
            run_at=deadline,
            payload=payload,
            generation=(int(latest.generation) + 1) if latest is not None else 1,
        )

    async def consents(self, user_id: uuid.UUID) -> list[dict[str, Any]]:
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id)
            rows = (
                await uow.session.execute(
                    select(Consent)
                    .where(Consent.user_id == user_id)
                    .order_by(Consent.created_at, Consent.id)
                )
            ).scalars()
            return [
                {
                    "id": str(c.id),
                    "role": c.role,
                    "consent_type": c.consent_type,
                    "version": c.version,
                    "content_sha256": c.content_sha256,
                    "language": c.language,
                    "granted": c.granted,
                    "granted_at": c.granted_at,
                    "withdrawn_at": c.withdrawn_at,
                }
                for c in rows
            ]
        raise AssertionError("unit of work suppressed a return")

    async def consent(
        self,
        user_id: uuid.UUID,
        kind: str,
        notice: str,
        version: str,
        granted: bool,
        ip_hash: str,
        agent: str | None,
    ) -> dict[str, str]:
        if (
            notice not in _NOTICES
            or _NOTICES[notice][0] != version
            or self.settings.app_env.value == "prod"
        ):
            raise ServiceUnavailable(details={"reason": "approved_notice_unavailable"})
        now = self.clock.now()
        async with UnitOfWork(self.sessions) as uow:
            user = await repo.account(uow.session, user_id, lock=True)
            if user.language != "en":
                raise ServiceUnavailable(details={"reason": "localized_notice_unavailable"})
            role = await repo.role(uow.session, user_id, kind, lock=True)
            previous = (
                await uow.session.execute(
                    select(Consent)
                    .where(
                        Consent.user_id == user_id,
                        Consent.role == kind,
                        Consent.consent_type == notice,
                    )
                    .order_by(Consent.created_at.desc(), Consent.id.desc())
                    .limit(1)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if not granted and (previous is None or not previous.granted or previous.withdrawn_at):
                raise Conflict(details={"reason": "consent_not_granted"})
            if (
                granted
                and previous is not None
                and previous.granted
                and previous.withdrawn_at is None
                and previous.version == version
            ):
                return {"id": str(previous.id), "status": "granted"}
            if previous and previous.granted and previous.withdrawn_at is None:
                previous.withdrawn_at = now
            content = _NOTICES[notice][1]
            row = Consent(
                user_id=user_id,
                role=kind,
                consent_type=notice,
                version=version,
                content_sha256=hashlib.sha256(content.encode()).hexdigest(),
                language="en",  # the actual language of the synthetic served content
                granted=granted,
                granted_at=now if granted else None,
                withdrawn_at=None if granted else now,
                ip_hash=ip_hash,
                user_agent=agent,
            )
            uow.session.raw.add(row)
            if not granted and role.role_status == "active":
                role.role_status = "incomplete"
                other = (
                    await uow.session.execute(
                        select(UserRoleAssignment.id).where(
                            UserRoleAssignment.user_id == user_id,
                            UserRoleAssignment.role_status == "active",
                            UserRoleAssignment.id != role.id,
                        )
                    )
                ).scalar_one_or_none()
                if other is None:
                    user.status = "profile_incomplete"
            await uow.session.flush()
            return {"id": str(row.id), "status": "granted" if granted else "withdrawn"}
        raise AssertionError("unit of work suppressed a return")

    async def _ready(self, session: Any, user: User, kind: str, row: Any) -> None:
        if user.adult_eligibility_status not in {"self_declared", "independently_verified"}:
            raise ValidationFailed(details={"reason": "AGE_NOT_ESTABLISHED"})
        if kind == "worker":
            if (
                not isinstance(row, WorkerProfile)
                or not row.full_name
                or not row.state_id
                or not row.district_id
                or not row.block_id
                or row.experience_years is None
            ):
                raise ValidationFailed(details={"reason": "worker_profile_incomplete"})
            primary = (
                await session.execute(
                    select(WorkerTrade)
                    .join(Trade, WorkerTrade.trade_id == Trade.id)
                    .where(
                        WorkerTrade.worker_id == row.id,
                        WorkerTrade.is_primary.is_(True),
                        Trade.is_active.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if primary is None or user.phone_verified_at is None:
                raise ValidationFailed(details={"reason": "worker_profile_incomplete"})
        else:
            if (
                not isinstance(row, EmployerProfile)
                or row.employer_type not in {"individual", "organisation"}
                or not row.display_name
                or not all((row.state_id, row.district_id, row.block_id))
            ):
                raise ValidationFailed(details={"reason": "employer_profile_incomplete"})
            if row.employer_type == "organisation" and not all(
                (row.contact_person_name, row.contact_person_role)
            ):
                raise ValidationFailed(details={"reason": "employer_profile_incomplete"})
        await self._location(session, row.state_id, row.district_id, row.block_id)
        if kind == "employer" and row.category_id:
            cat = (
                await session.execute(
                    select(EmployerCategory.id).where(
                        EmployerCategory.id == row.category_id, EmployerCategory.is_active.is_(True)
                    )
                )
            ).scalar_one_or_none()
            if cat is None:
                raise ValidationFailed(details={"reason": "inactive_category"})
        for notice in _NOTICES:
            recent = (
                await session.execute(
                    select(Consent)
                    .where(
                        Consent.user_id == user.id,
                        Consent.role == kind,
                        Consent.consent_type == notice,
                    )
                    .order_by(Consent.created_at.desc(), Consent.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if not consent_is_current(recent, notice):
                raise Forbidden(details={"reason": "CONSENT_REQUIRED"})

    async def submit(self, user_id: uuid.UUID, kind: str) -> dict[str, str]:
        if self.settings.app_env.value == "prod":
            raise ServiceUnavailable(details={"reason": "approved_notice_unavailable"})
        auto_enabled = bool(await self.registry.get_fresh("AUTO_APPROVE_ENABLED"))
        now = self.clock.now()
        async with UnitOfWork(self.sessions) as uow:
            user = await repo.account(uow.session, user_id, lock=True)
            role = await repo.role(uow.session, user_id, kind, lock=True)
            if role.role_status == "active":
                return {"status": "active"}
            if role.role_status == "suspended":
                raise Forbidden(details={"reason": "role_suspended"})
            row = await repo.profile(uow.session, user_id, kind, lock=True)
            await self._ready(uow.session, user, kind, row)
            pending = (
                await uow.session.execute(
                    select(ApprovalRequest)
                    .where(
                        ApprovalRequest.user_id == user_id,
                        ApprovalRequest.role == kind,
                        ApprovalRequest.state == "submitted",
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if pending is not None:
                return {"status": "under_review", "request_id": str(pending.id)}
            risk = (
                await uow.session.execute(
                    select(RiskFlag.id)
                    .where(RiskFlag.user_id == user_id, RiskFlag.status == "open")
                    .limit(1)
                )
            ).scalar_one_or_none()
            auto = auto_enabled and not risk and user.phone_verified_at is not None
            if auto:
                role.role_status = "active"
                user.status = "active"
                return {"status": "active"}
            approval = ApprovalRequest(
                user_id=user_id,
                role=kind,
                proposed_fields={"profile_id": str(row.id)},
                state="submitted",
                submitted_at=now,
                due_at=now + dt.timedelta(hours=24),
            )
            uow.session.raw.add(approval)
            role.role_status = "under_review"
            if user.status != "active":
                user.status = "under_review"
            await uow.session.flush()
            # Prompt 09: the approval queue SLA timers commit atomically with
            # this submission (durable identity per approval request).
            for action_type, hours in scheduler_service.APPROVAL_SLA_ACTIONS:
                await scheduler_service.schedule(
                    uow.session,
                    action_type=action_type,
                    entity_type="approval_request",
                    entity_id=approval.id,
                    run_at=now + dt.timedelta(hours=hours),
                    payload={"submitted_at": now.isoformat()},
                )
            return {"status": "under_review", "request_id": str(approval.id)}
        raise AssertionError("unit of work suppressed a return")

    async def change(
        self, user_id: uuid.UUID, kind: str, proposed: dict[str, Any]
    ) -> dict[str, str]:
        allowed = (
            {"full_name"}
            if kind == "worker"
            else {
                "display_name",
                "contact_person_name",
                "employer_type",
                "gst_number",
                "labour_licence_number",
            }
        )
        if not proposed or proposed.keys() - allowed:
            raise ValidationFailed(details={"reason": "unsupported_profile_change"})
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id, lock=True)
            role = await repo.role(uow.session, user_id, kind)
            if role.role_status != "active":
                raise Conflict(details={"reason": "role_not_active"})
            existing = (
                await uow.session.execute(
                    select(ProfileChangeRequest)
                    .where(
                        ProfileChangeRequest.user_id == user_id,
                        ProfileChangeRequest.role == kind,
                        ProfileChangeRequest.state == "submitted",
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if existing:
                raise Conflict(details={"reason": "profile_change_pending"})
            current = await repo.profile(uow.session, user_id, kind, lock=True)
            row = ProfileChangeRequest(
                user_id=user_id,
                role=kind,
                proposed_fields=proposed,
                baseline_hash=profile_change_baseline(current, proposed),
                state="submitted",
                submitted_at=self.clock.now(),
                due_at=self.clock.now() + dt.timedelta(hours=24),
            )
            uow.session.raw.add(row)
            await uow.session.flush()
            return {"id": str(row.id), "status": "submitted"}
        raise AssertionError("unit of work suppressed a return")

    async def changes(self, user_id: uuid.UUID) -> list[dict[str, Any]]:
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id)
            rows = (
                await uow.session.execute(
                    select(ProfileChangeRequest)
                    .where(ProfileChangeRequest.user_id == user_id)
                    .order_by(ProfileChangeRequest.created_at.desc())
                )
            ).scalars()
            return [
                {
                    "id": str(r.id),
                    "role": r.role,
                    "status": r.state,
                    "proposed_fields": r.proposed_fields,
                }
                for r in rows
            ]
        raise AssertionError("unit of work suppressed a return")

    async def withdraw_change(self, user_id: uuid.UUID, change_id: uuid.UUID) -> dict[str, str]:
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id, lock=True)
            row = (
                await uow.session.execute(
                    select(ProfileChangeRequest)
                    .where(
                        ProfileChangeRequest.id == change_id,
                        ProfileChangeRequest.user_id == user_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                raise NotFound()
            if row.state != "submitted":
                raise Conflict(details={"reason": "change_not_pending"})
            row.state = "withdrawn"
            return {"status": "withdrawn"}
        raise AssertionError("unit of work suppressed a return")

    async def public(self, user_id: uuid.UUID, kind: str) -> dict[str, Any]:
        async with UnitOfWork(self.sessions) as uow:
            user = (
                await uow.session.execute(
                    select(User).where(
                        User.id == user_id, User.status == "active", User.deleted_at.is_(None)
                    )
                )
            ).scalar_one_or_none()
            role = (
                await uow.session.execute(
                    select(UserRoleAssignment).where(
                        UserRoleAssignment.user_id == user_id,
                        UserRoleAssignment.role == kind,
                        UserRoleAssignment.role_status == "active",
                    )
                )
            ).scalar_one_or_none()
            if user is None or role is None or user.adult_eligibility_status == "unknown":
                raise NotFound()
            row = await repo.profile(uow.session, user_id, kind)
            if not all((row.state_id, row.district_id, row.block_id)):
                raise NotFound()
            if isinstance(row, WorkerProfile) and not row.full_name:
                raise NotFound()
            if isinstance(row, EmployerProfile) and not row.display_name:
                raise NotFound()
            result: dict[str, Any] = {
                "id": str(row.id),
                "user_id": str(user_id),
                "name": row.full_name if isinstance(row, WorkerProfile) else row.display_name,
                "district_id": str(row.district_id),
                "block_id": str(row.block_id),
                "honour_score": row.honour_score,
                "honour_label": row.honour_label,
                "jobs_completed": row.jobs_completed,
                "verification_level": row.verification_level,
            }
            if isinstance(row, WorkerProfile):
                result["trades"] = await self._trades(uow.session, row.id)
                result["is_available"] = effective_available(
                    is_available=row.is_available,
                    available_updated_at=row.available_updated_at,
                    now=self.clock.now(),
                )
            return result
        raise AssertionError("unit of work suppressed a return")

    async def documents(self, user_id: uuid.UUID) -> list[dict[str, str]]:
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id)
            rows = (
                await uow.session.execute(
                    select(VerificationDocument)
                    .where(VerificationDocument.user_id == user_id)
                    .order_by(VerificationDocument.created_at.desc())
                )
            ).scalars()
            return [
                {"id": str(r.id), "role": r.role, "doc_type": r.doc_type, "status": r.status}
                for r in rows
            ]
        raise AssertionError("unit of work suppressed a return")

    async def document(
        self, user_id: uuid.UUID, kind: str, doc_type: str, file_id: uuid.UUID
    ) -> dict[str, str]:
        purpose = {
            "labour_card": "labour_card",
            "e_shram": "id_document",
            "gst": "gst_doc",
            "other_id": "id_document",
        }.get(doc_type)
        if purpose is None:
            raise ValidationFailed(details={"reason": "unsupported_document_type"})
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id, lock=True)
            await repo.role(uow.session, user_id, kind)
            file = (
                await uow.session.execute(
                    select(File).where(
                        File.id == file_id,
                        File.owner_user_id == user_id,
                        File.purpose == purpose,
                        File.scanned_status == "clean",
                        File.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if file is None:
                raise NotFound()
            previous = (
                await uow.session.execute(
                    select(VerificationDocument).where(
                        VerificationDocument.file_id == file_id,
                        VerificationDocument.user_id == user_id,
                        VerificationDocument.role == kind,
                        VerificationDocument.doc_type == doc_type,
                    )
                )
            ).scalar_one_or_none()
            if previous:
                return {"id": str(previous.id), "status": previous.status}
            row = VerificationDocument(
                user_id=user_id, role=kind, doc_type=doc_type, file_id=file_id, status="pending"
            )
            uow.session.raw.add(row)
            await uow.session.flush()
            return {"id": str(row.id), "status": "pending"}
        raise AssertionError("unit of work suppressed a return")
