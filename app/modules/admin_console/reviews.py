"""Scope-bound review queues and atomic review decisions."""

from __future__ import annotations

import contextlib
import datetime as dt
import uuid
from typing import Any

from app.core.config import AppEnv, StorageBackend
from app.core.errors import (
    Conflict,
    Forbidden,
    InvalidStateTransition,
    NotFound,
    ServiceUnavailable,
    ValidationFailed,
)
from app.core.pagination import CursorCodec
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.identity import AdminUser, EmployerProfile
from app.modules.admin_auth.audit import audit
from app.modules.admin_auth.permissions import RECOVERY, REVIEW
from app.modules.admin_auth.service import AdminAuth, Principal
from app.modules.admin_console import repository as repo
from app.modules.reference.settings_service import SettingsService
from app.modules.scheduler import service as scheduler_service
from app.modules.scheduler.service import InvalidActionStateError
from app.modules.users import repository as profiles
from app.modules.users.service import ProfileService, profile_change_baseline
from app.modules.users.storage import make_storage


def permission(kind: str) -> str:
    return RECOVERY if kind == "phone-recoveries" else REVIEW


def independent(actor: AdminUser, user_id: uuid.UUID | None) -> None:
    if not actor.review_identity_attested or (
        user_id is not None and actor.linked_user_id == user_id
    ):
        raise Forbidden(details={"reason": "independent_reviewer_required"})


def summary(row: Any, now: dt.datetime) -> dict[str, Any]:
    due = getattr(row, "due_at", None)
    result = {
        "id": str(row.id),
        "state": repo.state_of(row),
        "role": getattr(row, "role", None),
        "submitted_at": (getattr(row, "submitted_at", None) or row.created_at).isoformat(),
        "due_at": due.isoformat() if due else None,
        "overdue": bool(due and due <= now and row.state == "submitted"),
    }
    if hasattr(row, "expires_at"):
        result.update(
            expires_at=row.expires_at.isoformat(),
            new_phone_verified=row.new_phone_verified_at is not None,
        )
    return result


class Reviews:
    def __init__(self, auth: AdminAuth, settings_service: SettingsService) -> None:
        self.auth = auth
        self.settings = auth.settings
        self.profiles = ProfileService(auth.sessions, auth.clock, auth.settings, settings_service)

    async def queue(
        self,
        principal: Principal,
        kind: str,
        *,
        limit: int,
        cursor: str | None,
        role: str | None,
        older_seconds: int | None,
        flagged: bool | None,
    ) -> dict[str, Any]:
        now = self.auth.clock.now()
        filters = {"kind": kind, "role": role, "older_seconds": older_seconds, "flagged": flagged}
        caller = str(principal.actor)
        codec = CursorCodec(
            self.settings.app_secret.get_secret_value(),
            ttl_seconds=self.settings.pagination_cursor_ttl_seconds,
        )
        position = codec.decode(cursor, filters=filters, caller=caller, now=now) if cursor else None
        async with UnitOfWork(self.auth.sessions) as uow:
            actor, _ = await self.auth.authorize(uow.session, principal, permission(kind))
            independent(actor, None)
            rows = await repo.queue(
                uow.session,
                kind,
                limit=limit + 1,
                cursor=position,
                exclude=actor.linked_user_id,
                role=role,
                older_than=now - dt.timedelta(seconds=older_seconds)
                if older_seconds is not None
                else None,
                flagged=flagged,
            )
            next_cursor = None
            if len(rows) > limit:
                last = rows[limit - 1]
                next_cursor = codec.encode(
                    created_at=last.created_at,
                    row_id=last.id,
                    now=now,
                    filters=filters,
                    caller=caller,
                )
            audit(
                uow.session,
                actor=actor.id,
                action="admin.review_queue",
                entity=kind,
                target=actor.id,
                now=now,
            )
            return {
                "items": [summary(row, now) for row in rows[:limit]],
                "next_cursor": next_cursor,
            }
        raise AssertionError("unit of work suppressed a result")

    async def detail(self, principal: Principal, kind: str, target: uuid.UUID) -> dict[str, Any]:
        async with UnitOfWork(self.auth.sessions) as uow:
            actor, _ = await self.auth.authorize(uow.session, principal, permission(kind))
            row = await repo.review(uow.session, kind, target)
            independent(actor, row.user_id)
            now = self.auth.clock.now()
            audit(
                uow.session,
                actor=actor.id,
                action="admin.review_detail",
                entity=kind,
                target=target,
                now=now,
            )
            evidence = await repo.evidence_rows(uow.session, kind, row)
            result = {
                **summary(row, now),
                "evidence": [
                    {"id": str(item.id), "type": item.doc_type} for item in evidence[:100]
                ],
            }
            if kind == "phone-recoveries" and row.encrypted_explanation:
                result["explanation"] = self.auth.cipher.decrypt(
                    row.encrypted_explanation, f"recovery-explanation:{target}"
                )
            if kind == "profile-change-requests":
                # Do not log or audit raw identity values.
                result["proposed_fields"] = row.proposed_fields
            return result
        raise AssertionError("unit of work suppressed a result")

    async def evidence(
        self, principal: Principal, kind: str, target: uuid.UUID, evidence_id: uuid.UUID
    ) -> dict[str, str | int]:
        async with UnitOfWork(self.auth.sessions) as uow:
            actor, _ = await self.auth.authorize(uow.session, principal, permission(kind))
            row = await repo.review(uow.session, kind, target, lock=True)
            independent(actor, row.user_id)
            now = self.auth.clock.now()
            if repo.state_of(row) != repo.PENDING[kind] or (
                kind == "phone-recoveries"
                and (row.expires_at <= now or not row.new_phone_verified_at)
            ):
                raise NotFound()
            if self.settings.is_production:
                raise ServiceUnavailable(
                    details={"reason": "production_evidence_policy_unavailable"}
                )
            association = next(
                (
                    item
                    for item in await repo.evidence_rows(uow.session, kind, row)
                    if item.id == evidence_id
                ),
                None,
            )
            if association is None:
                raise NotFound()
            file = await repo.clean_file(uow.session, association, row, kind)
            if self.settings.storage_backend is StorageBackend.S3 and not file.storage_version_id:
                raise ServiceUnavailable()
            file_id, key, version = file.id, file.storage_key, file.storage_version_id
            audit(
                uow.session,
                actor=actor.id,
                action="admin.review_evidence_access",
                entity=kind,
                target=target,
                now=now,
                after={"evidence_id": str(evidence_id)},
            )
        until = int(self.auth.clock.now().timestamp()) + 60
        url = await make_storage(self.settings).download_url(file_id, key, until, version)
        return {"download_url": url, "expires_at": until}

    async def check_scope(self, principal: Principal, kind: str, target: uuid.UUID) -> None:
        async with UnitOfWork(self.auth.sessions) as uow:
            actor, _ = await self.auth.authorize(
                uow.session, principal, permission(kind), recent=kind == "phone-recoveries"
            )
            row = await repo.review(uow.session, kind, target)
            independent(actor, row.user_id)

    async def decide(
        self,
        session: TransactionSession,
        principal: Principal,
        kind: str,
        target: uuid.UUID,
        *,
        accept: bool,
        reason: str,
        explanation: str | None,
        assessed: list[uuid.UUID],
    ) -> dict[str, Any]:
        actor, _ = await self.auth.authorize(
            session, principal, permission(kind), recent=kind == "phone-recoveries"
        )
        peek = await repo.review(session, kind, target)
        independent(actor, peek.user_id)
        user = await repo.subject(session, peek.user_id)
        row = await repo.review(session, kind, target, lock=True)
        if user.id != row.user_id:
            raise Conflict()
        now = self.auth.clock.now()
        before = repo.state_of(row)
        if before != repo.PENDING[kind]:
            raise InvalidStateTransition()
        if user.status in {"suspended", "deleted"} or user.deleted_at is not None:
            raise Conflict()
        if kind != "phone-recoveries" and assessed:
            raise ValidationFailed()
        if kind == "phone-recoveries":
            if row.expires_at <= now or not row.new_phone_verified_at or not row.old_identity_hash:
                raise Conflict()
            if accept:
                if self.settings.app_env is not AppEnv.TEST:
                    raise ServiceUnavailable(
                        details={"reason": "production_recovery_evidence_policy_unavailable"}
                    )
                if not row.encrypted_target or not assessed or len(set(assessed)) != len(assessed):
                    raise ValidationFailed(details={"reason": "independent_evidence_required"})
                evidence = {item.id: item for item in await repo.evidence_rows(session, kind, row)}
                for evidence_id in assessed:
                    if evidence_id not in evidence:
                        raise NotFound()
                    await repo.clean_file(session, evidence[evidence_id], row, kind)
                from app.modules.auth.recovery import recovery_old_identity

                if (
                    recovery_old_identity(self.settings.otp_hmac_secret.get_secret_value(), user)
                    != row.old_identity_hash
                ):
                    raise Conflict(details={"reason": "old_identity_changed"})
                row.review_evidence_ids = sorted(str(eid) for eid in assessed)
                repo.outbox(
                    session,
                    event="recovery.old_phone_notice_requested",
                    target=target,
                    kind=kind,
                    payload={"request_id": str(target)},
                    now=now,
                )
            row.state = "approved" if accept else "rejected"
            row.reviewed_by = actor.id
            row.decision_code = reason
            if explanation:
                row.encrypted_decision_reason = self.auth.cipher.encrypt(
                    explanation, f"review-reason:{kind}:{target}"
                )
        elif kind == "verification-documents":
            if accept:
                if self.settings.app_env is not AppEnv.TEST:
                    raise ServiceUnavailable(
                        details={"reason": "document_evidence_policy_unavailable"}
                    )
                await repo.clean_file(session, row, row, kind)
            row.status = "accepted" if accept else "rejected"
            row.reviewed_at = now
            row.reviewed_by = actor.id
            # Preserve the public machine-readable rejection reason; free text is not exposed.
            row.reject_reason = reason if not accept else None
        else:
            role = await profiles.role(session, user.id, row.role, lock=True)
            profile = await profiles.profile(session, user.id, row.role, lock=True)
            if accept:
                if self.settings.is_production:
                    raise ServiceUnavailable(details={"reason": "approved_notice_unavailable"})
                if user.phone_verified_at is None:
                    raise Conflict(details={"reason": "verified_phone_required"})
                if await repo.flagged(session, user.id):
                    raise Conflict(details={"reason": "unresolved_review_risk"})
                if row.document_refs:
                    linked_evidence = await repo.evidence_rows(session, kind, row)
                    if {str(item.id) for item in linked_evidence} != set(row.document_refs):
                        raise NotFound()
                    for item in linked_evidence:
                        if item.status != "accepted":
                            raise Conflict(details={"reason": "document_review_required"})
                        await repo.clean_file(session, item, row, kind)
            if kind == "approvals":
                if role.role_status != "under_review":
                    raise InvalidStateTransition()
                if accept:
                    if (row.proposed_fields or {}).get("profile_id") != str(profile.id):
                        raise Conflict(details={"reason": "invalid_profile_scope"})
                    await self.profiles._ready(session, user, row.role, profile)
                    role.role_status = "active"
                    user.status = "active"
                else:
                    role.role_status = "rejected"
                    if user.status == "under_review":
                        user.status = "profile_incomplete"
            elif accept:
                if role.role_status != "active":
                    raise InvalidStateTransition()
                proposals = row.proposed_fields or {}
                allowed = (
                    {"full_name"}
                    if row.role == "worker"
                    else {
                        "display_name",
                        "contact_person_name",
                        "employer_type",
                        "gst_number",
                        "labour_licence_number",
                    }
                )
                if (
                    not proposals
                    or proposals.keys() - allowed
                    or row.baseline_hash != profile_change_baseline(profile, proposals)
                ):
                    raise Conflict(details={"reason": "stale_or_unsupported_profile_change"})
                for key, value in proposals.items():
                    if not isinstance(value, str) or not 2 <= len(value.strip()) <= (
                        32
                        if key == "gst_number"
                        else 80
                        if key in {"full_name", "display_name", "contact_person_name"}
                        else 100
                    ):
                        raise ValidationFailed()
                    if key == "employer_type" and value not in ("organisation", "individual"):
                        raise ValidationFailed()
                    setattr(profile, key, value.strip())
                if "gst_number" in proposals and isinstance(profile, EmployerProfile):
                    profile.gst_verified = False
                await self.profiles._ready(session, user, row.role, profile)
            row.state = "approved" if accept else "rejected"
            row.reviewed_by = actor.id
            row.reason = reason
        if kind == "approvals":
            # Prompt 09: a decided review makes the SLA timers pointless, so
            # they are cancelled in the same transaction (E11 step 6). A timer
            # that already fired is reported, never retroactively cancelled,
            # and legacy submissions without timers are simply skipped.
            for action_type, _hours in scheduler_service.APPROVAL_SLA_ACTIONS:
                with contextlib.suppress(InvalidActionStateError):
                    await scheduler_service.cancel(
                        session,
                        action_type=action_type,
                        entity_id=target,
                        reason="review_decided",
                        now=now,
                    )
        after = repo.state_of(row)
        audit_after: dict[str, Any] = {"state": after}
        if explanation and kind != "phone-recoveries":
            audit_after["encrypted_reason"] = self.auth.cipher.encrypt(
                explanation, f"review-reason:{kind}:{target}"
            )
        audit(
            session,
            actor=actor.id,
            action="admin.review_decision",
            entity=kind,
            target=target,
            reason=reason,
            now=now,
            before={"state": before},
            after=audit_after,
        )
        if kind == "phone-recoveries" and not accept:
            repo.outbox(
                session,
                event="recovery.review_rejected",
                target=target,
                kind=kind,
                now=now,
                payload={
                    "request_id": str(target),
                    "user_id": str(user.id),
                    "language": user.language,
                },
            )
        elif kind != "phone-recoveries":
            event = (
                ("account_approved" if accept else "account_rejected")
                if kind == "approvals"
                else f"{kind}.decided"
            )
            repo.outbox(
                session,
                event=event,
                target=target,
                kind=kind,
                now=now,
                payload={
                    "user_id": str(user.id),
                    "role": row.role,
                    "state": after,
                    "language": user.language,
                },
            )
        return {"id": str(target), "state": after}
