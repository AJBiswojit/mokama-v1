"""
Affirmative, purpose-specific AI consent (Prompt 19 consent and privacy batch).

This extends the existing ``consents`` table and its gate (``consent_is_current``); it is not a
second consent system. Three purposes are added (migration 0013):

* ``ai_processing``: AI job-parse and other text processing.

* ``voice_processing``: speech-to-text and text-to-speech processing of the account's audio.

* ``ai_evaluation_retention``: optional, separate opt-in for evaluation retention. It never
authorises processing, and processing consent never authorises it.

Rules enforced here:

* Consent is affirmative and per purpose. It is never inferred from registration, general terms, a
  previous upload, an existing job, continued use, or consent given for another purpose.

* Account level: the rows carry no role, so switching roles cannot change which consent applies.

* History is append-only. A grant or withdrawal appends a row. Prior rows are never updated, and a
  database trigger refuses UPDATE and DELETE on AI purpose rows.

* The current state is the latest row for (account, purpose). It is current only if it is a grant,
  not withdrawn, with the expected notice version and content digest. Any other state fails closed
  with the same ``CONSENT_REQUIRED`` reason, so refusals never disclose which condition failed.

* The account row is the serialization point. Grants and withdrawals take it ``FOR UPDATE``.
Processing authorisation takes it ``FOR SHARE``. A withdrawal therefore either commits before an
authorisation reads the state, or waits until the authorisation transaction has committed.

Notice text is synthetic and is refused in production until an owner-approved notice catalogue
exists.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy import select

from app.core.clock import Clock
from app.core.errors import Conflict, Forbidden, ValidationFailed
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.enums import ConsentType
from app.db.models.identity import Consent, User
from app.modules.ai.budget import AIUnavailableError
from app.modules.discovery import eligibility as discovery_eligibility
from app.modules.users.service import consent_is_current

PURPOSE_AI_PROCESSING: Final = ConsentType.AI_PROCESSING.value
PURPOSE_VOICE_PROCESSING: Final = ConsentType.VOICE_PROCESSING.value
PURPOSE_EVALUATION_RETENTION: Final = ConsentType.AI_EVALUATION_RETENTION.value
AI_PURPOSES: Final = (PURPOSE_AI_PROCESSING, PURPOSE_VOICE_PROCESSING, PURPOSE_EVALUATION_RETENTION)

#: Synthetic test notices: ``purpose -> (version, content)``. Not approved legal text.
#: Production refuses grants (``approved_notice_unavailable``), so AI processing is
#: unavailable there until owner-approved
#: notice text is supplied. Tests may replace an entry to simulate an obsolete or re-issued notice.
AI_NOTICES: dict[str, tuple[str, str]] = {
    PURPOSE_AI_PROCESSING: (
        "ai-processing-test-v1",
        "Synthetic test notice for AI processing. Not for production.",
    ),
    PURPOSE_VOICE_PROCESSING: (
        "voice-processing-test-v1",
        "Synthetic test notice for voice processing. Not for production.",
    ),
    PURPOSE_EVALUATION_RETENTION: (
        "ai-evaluation-test-v1",
        "Synthetic test notice for optional evaluation retention. Not for production.",
    ),
}

#: The one refusal reason every not-current state returns. Identical for missing,
#: withdrawn, obsolete,
#: or another account's consent, so the response never discloses account information.
CONSENT_REQUIRED: Final = "CONSENT_REQUIRED"


def _digest(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def _expected(purpose: str) -> tuple[str, str]:
    version, content = AI_NOTICES[purpose]
    return version, _digest(content)


async def _latest(session: TransactionSession, account: uuid.UUID, purpose: str) -> Consent | None:
    return (
        (
            await session.raw.execute(
                select(Consent)
                .where(
                    Consent.user_id == account,
                    Consent.role.is_(None),
                    Consent.consent_type == purpose,
                )
                .order_by(Consent.created_at.desc(), Consent.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


def _current(row: Consent | None, purpose: str) -> bool:
    return consent_is_current(row, purpose, catalogue=AI_NOTICES)


async def _lock_account(session: TransactionSession, account: uuid.UUID, *, shared: bool) -> User:
    """Lock the account row. Shared for authorisation, exclusive for grant and withdrawal."""
    stmt = select(User).where(User.id == account)
    stmt = stmt.with_for_update(read=True) if shared else stmt.with_for_update()
    row = (await session.raw.execute(stmt)).scalar_one_or_none()
    if row is None or row.deleted_at is not None or row.status in {"deleted", "suspended"}:
        raise Forbidden(details={"reason": "account_unavailable"})
    return row


async def require_granted(session: TransactionSession, account: uuid.UUID, purpose: str) -> None:
    """Authoritative check inside the caller's transaction. Refuses unless ``purpose`` is current.

    Takes the account lock in shared mode, so a concurrent withdrawal waits for this transaction.
    Raises ``Forbidden(CONSENT_REQUIRED)``; the caller's transaction is rolled back by the raise.
    """
    if purpose not in AI_PURPOSES:
        raise ValueError(f"unknown AI consent purpose: {purpose}")
    await _lock_account(session, account, shared=True)
    if not _current(await _latest(session, account, purpose), purpose):
        raise Forbidden(details={"reason": CONSENT_REQUIRED})


async def is_granted_now(sessions: Any, account: uuid.UUID, purpose: str) -> bool:
    """Read-only check in its own short transaction, to avoid spending quota on a refusal.

    It is not the authorisation: :func:`require_granted` inside the reservation and submission
    transactions is.
    """
    async with UnitOfWork(sessions) as uow:
        return _current(await _latest(uow.session, account, purpose), purpose)
    raise AssertionError("unit of work suppressed a return")


async def status(sessions: Any, account: uuid.UUID) -> list[dict[str, Any]]:
    """Current state per AI purpose. Reads only the caller's own rows."""
    out: list[dict[str, Any]] = []
    async with UnitOfWork(sessions) as uow:
        for purpose in AI_PURPOSES:
            row = await _latest(uow.session, account, purpose)
            version, _digest_value = _expected(purpose)
            out.append(
                {
                    "purpose": purpose,
                    "granted": _current(row, purpose),
                    "notice_version": version,
                    "consented_version": row.version if row is not None else None,
                    "granted_at": row.granted_at if row is not None and row.granted else None,
                    "withdrawn_at": row.withdrawn_at if row is not None else None,
                }
            )
    return out


async def grant(
    sessions: Any,
    clock: Clock,
    *,
    production: bool,
    account: uuid.UUID,
    purpose: str,
    version: str,
    ip_hash: str,
    agent: str | None,
) -> dict[str, Any]:
    """Record an affirmative grant. Idempotent: a repeat of the current grant appends nothing."""
    if purpose not in AI_PURPOSES:
        raise ValidationFailed(details={"errors": [{"field": "purpose", "reason": "unknown"}]})
    if production:
        # No owner-approved notice exists for production: refuse with the neutral AI fallback.
        raise AIUnavailableError(details={"reason": "approved_notice_unavailable"})
    expected_version, expected_digest = _expected(purpose)
    if version != expected_version:
        raise Conflict(details={"reason": "notice_version_not_current"})
    now = clock.now()
    async with UnitOfWork(sessions) as uow:
        user = await _lock_account(uow.session, account, shared=False)
        if user.language != "en":
            raise AIUnavailableError(details={"reason": "localized_notice_unavailable"})
        # Adult (18+) is the platform's single eligibility rule, not a second date-of-birth check.
        if user.adult_eligibility_status not in discovery_eligibility.ADULT_ELIGIBLE_STATES:
            raise Forbidden(details={"reason": "adult_required"})
        latest = await _latest(uow.session, account, purpose)
        if _current(latest, purpose):
            return {"purpose": purpose, "granted": True, "changed": False}
        uow.session.raw.add(
            Consent(
                user_id=account,
                role=None,
                consent_type=purpose,
                version=expected_version,
                content_sha256=expected_digest,
                language="en",
                granted=True,
                granted_at=now,
                withdrawn_at=None,
                ip_hash=ip_hash,
                user_agent=agent,
            )
        )
        await uow.session.flush()
        return {"purpose": purpose, "granted": True, "changed": True}
    raise AssertionError("unit of work suppressed a return")


async def withdraw(
    sessions: Any,
    clock: Clock,
    *,
    account: uuid.UUID,
    purpose: str,
    ip_hash: str,
    agent: str | None,
) -> dict[str, Any]:
    """Withdraw consent for one purpose. Idempotent: nothing granted means nothing changes.

    Appends a withdrawal row. Does not touch the account's role status (unlike terms withdrawal), so
    declining or withdrawing AI consent never removes ordinary platform access.
    """
    if purpose not in AI_PURPOSES:
        raise ValidationFailed(details={"errors": [{"field": "purpose", "reason": "unknown"}]})
    now = clock.now()
    async with UnitOfWork(sessions) as uow:
        await _lock_account(uow.session, account, shared=False)
        latest = await _latest(uow.session, account, purpose)
        if latest is None or not latest.granted or latest.withdrawn_at is not None:
            return {"purpose": purpose, "granted": False, "changed": False}
        uow.session.raw.add(
            Consent(
                user_id=account,
                role=None,
                consent_type=purpose,
                version=latest.version,
                content_sha256=latest.content_sha256,
                language="en",
                granted=False,
                granted_at=None,
                withdrawn_at=now,
                ip_hash=ip_hash,
                user_agent=agent,
            )
        )
        await uow.session.flush()
        return {"purpose": purpose, "granted": False, "changed": True}
    raise AssertionError("unit of work suppressed a return")


def expected_notice(purpose: str) -> Mapping[str, str]:
    """Current notice version and digest for a purpose (for clients that display the notice)."""
    version, digest = _expected(purpose)
    return {"purpose": purpose, "version": version, "content_sha256": digest}


__all__ = [
    "AI_NOTICES",
    "AI_PURPOSES",
    "CONSENT_REQUIRED",
    "PURPOSE_AI_PROCESSING",
    "PURPOSE_EVALUATION_RETENTION",
    "PURPOSE_VOICE_PROCESSING",
    "expected_notice",
    "grant",
    "is_granted_now",
    "require_granted",
    "status",
    "withdraw",
]
