"""Affirmative, purpose-specific AI consent (Prompt 19 consent and privacy batch, Batch 19A).

This extends the existing ``consents`` table and its ``ConsentType`` enum. It is not a second
consent
system. Three purposes (migration 0013):

* ``ai_processing``: AI job-parse and other text processing.
* ``voice_processing``: speech-to-text and text-to-speech processing of the account's audio.
* ``ai_evaluation_retention``: optional, separate opt-in for evaluation retention. It never
authorises
  processing, and processing consent never authorises it.

Rules enforced here:

* Consent is affirmative and per purpose. It is never inferred from registration, general terms, a
  previous upload, an existing job, continued use, or consent for another purpose. Nothing is
  preselected.
* Account level: rows carry no role, so switching roles cannot change which consent applies.
* Each grant binds the account, the purpose, the notice version, the presented language, the exact
  notice-content digest, and the grant timestamp. The server selects the notice text and computes
  the
  digest from its own catalogue. A client supplies only the purpose, language and version, and
  cannot
  supply notice text or a digest.
* History is append-only. A grant or withdrawal appends a row. A database trigger refuses UPDATE and
  DELETE on AI purpose rows.
* The state for (account, purpose) is the latest row. It is ``granted`` only when that row is an
active
  grant whose version and digest still match the server catalogue entry for the language recorded on
  it. Otherwise the state is one of ``missing``, ``withdrawn`` or ``outdated``, or ``unavailable``
  when
  the catalogue has no approved entry (production). Each state maps to a distinct, frontend-
  actionable
  refusal; no internal budget, provider or account detail is included.
* Authorisation boundary: the account row is the serialisation point. Grants and withdrawals take it
  ``FOR UPDATE``. Processing authorisation takes it ``FOR SHARE`` inside the transaction that
  creates the
  reservation and again inside the transaction that authorises submission. A withdrawal that commits
  before an authorisation starts wins; an authorisation that commits first is a post-submission
  event.

Catalogue status: production has no owner-approved localized notice text yet, so production grants
and
processing are unavailable (fail closed). The non-production fixtures below are explicitly labelled
test material. They are not approved legal or translated notice text, and they are never served in
production. No native-language approval is claimed for any language.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy import func, select

from app.core.clock import Clock
from app.core.errors import AppError, Forbidden, ValidationFailed
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.enums import ConsentType
from app.db.models.identity import Consent, User
from app.modules.ai import tts_cache
from app.modules.ai.budget import AIUnavailableError
from app.modules.discovery import eligibility as discovery_eligibility

PURPOSE_AI_PROCESSING: Final = ConsentType.AI_PROCESSING.value
PURPOSE_VOICE_PROCESSING: Final = ConsentType.VOICE_PROCESSING.value
PURPOSE_EVALUATION_RETENTION: Final = ConsentType.AI_EVALUATION_RETENTION.value
AI_PURPOSES: Final = (PURPOSE_AI_PROCESSING, PURPOSE_VOICE_PROCESSING, PURPOSE_EVALUATION_RETENTION)

Purpose = Literal["ai_processing", "voice_processing", "ai_evaluation_retention"]
Language = Literal["en", "hi", "or"]
LANGUAGES: Final[tuple[str, ...]] = ("en", "hi", "or")

# : Owner-approved production notices: none yet (localized copy is a separate content verification
# item).
APPROVED_NOTICES: Final[dict[tuple[str, str], tuple[str, str]]] = {}

#: NON-PRODUCTION FIXTURES for automated tests and local development only. Each entry is explicitly
#: labelled, and the text is the same English fixture sentence for every language. It is not a
#: translation and must never be presented as approved notice text.
FIXTURE_NOTICES: Final[dict[tuple[str, str], tuple[str, str]]] = {
    (purpose, language): (
        f"{purpose}-fixture-{language}-v1",
        f"NON-PRODUCTION FIXTURE ({purpose}, presented as {language}). Not approved notice text.",
    )
    for purpose in AI_PURPOSES
    for language in LANGUAGES
}

#: The refusal text codes. Localized AI copy and new keys follow the translation policy; until the
#: approved catalogues contain consent copy, the neutral existing ``error.*`` message codes are used
#: with the stable machine code (see the content-gap record in docs/DECISIONS.md).
CONSENT_REQUIRED_CODE: Final = "AI_CONSENT_REQUIRED"
CONSENT_OUTDATED_CODE: Final = "AI_CONSENT_VERSION_OUTDATED"

ConsentState = Literal["granted", "missing", "withdrawn", "outdated", "unavailable"]


class ConsentRequiredError(AppError):
    """Missing or withdrawn AI consent for the authenticated account (403)."""

    code = CONSENT_REQUIRED_CODE
    http_status = 403
    message_code = "error.forbidden"
    default_message = "You do not have permission to perform this action."


class ConsentVersionOutdatedError(AppError):
    """The consent refers to a notice version that is no longer current (409)."""

    code = CONSENT_OUTDATED_CODE
    http_status = 409
    message_code = "error.conflict"
    default_message = "The request conflicts with the current state."


@dataclass(frozen=True)
class Notice:
    purpose: str
    language: str
    version: str
    content: str
    content_sha256: str
    fixture: bool


def _digest(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def notice_for(purpose: str, language: str, *, production: bool) -> Notice | None:
    """The server-side notice for a purpose and language, or ``None`` when none is approved."""
    catalogue = APPROVED_NOTICES if production else {**FIXTURE_NOTICES, **APPROVED_NOTICES}
    entry = catalogue.get((purpose, language))
    if entry is None:
        return None
    version, content = entry
    return Notice(
        purpose=purpose,
        language=language,
        version=version,
        content=content,
        content_sha256=_digest(content),
        fixture=(purpose, language) in FIXTURE_NOTICES
        and (purpose, language) not in APPROVED_NOTICES,
    )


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


def evaluate(row: Consent | None, purpose: str, *, production: bool) -> ConsentState:
    """Pure state evaluation for the latest history row. Fails closed on any mismatch."""
    if row is None:
        return "missing"
    if not row.granted or row.withdrawn_at is not None:
        return "withdrawn"
    notice = notice_for(purpose, row.language, production=production)
    if notice is None:
        return "unavailable"
    if row.version != notice.version or row.content_sha256 != notice.content_sha256:
        return "outdated"
    return "granted"


async def _lock_account(session: TransactionSession, account: uuid.UUID, *, shared: bool) -> User:
    """Lock the account row. Shared for authorisation, exclusive for grant and withdrawal."""
    stmt = select(User).where(User.id == account)
    stmt = stmt.with_for_update(read=True) if shared else stmt.with_for_update()
    row = (await session.raw.execute(stmt)).scalar_one_or_none()
    if row is None or row.deleted_at is not None or row.status in {"deleted", "suspended"}:
        raise Forbidden(details={"reason": "account_unavailable"})
    return row


def _raise_for(state: ConsentState) -> None:
    if state == "granted":
        return
    if state == "outdated":
        raise ConsentVersionOutdatedError()
    if state == "unavailable":
        raise AIUnavailableError(details={"reason": "approved_notice_unavailable"})
    raise ConsentRequiredError()


async def require_granted(
    session: TransactionSession,
    account: uuid.UUID,
    purpose: str,
    *,
    production: bool,
) -> str:
    """Authoritative check inside the caller's transaction. Returns the authorising notice version.

    Takes the account lock in shared mode, so a concurrent withdrawal waits for this
    transaction. Raises :class:`ConsentRequiredError` (403),
    :class:`ConsentVersionOutdatedError` (409) or ``AIUnavailableError``. The raise rolls back the
    caller's transaction, so nothing is reserved on refusal.
    """
    if purpose not in AI_PURPOSES:
        raise ValueError(f"unknown AI consent purpose: {purpose}")
    await _lock_account(session, account, shared=True)
    row = await _latest(session, account, purpose)
    _raise_for(evaluate(row, purpose, production=production))
    assert row is not None  # granted implies a row
    return row.version


async def current_state(
    sessions: Any, account: uuid.UUID, purpose: str, *, production: bool
) -> ConsentState:
    """Read-only state in its own short transaction, used before spending quota. Not
    authorisation."""
    async with UnitOfWork(sessions) as uow:
        state = evaluate(
            await _latest(uow.session, account, purpose), purpose, production=production
        )
    return state


async def require_state(
    sessions: Any, account: uuid.UUID, purpose: str, *, production: bool
) -> None:
    """Read-only pre-check with the same refusal mapping as :func:`require_granted`.

    It exists so a refused caller never spends quota. It is not the authorisation: the transactional
    checks in ``job_parse`` remain authoritative.
    """
    _raise_for(await current_state(sessions, account, purpose, production=production))


async def status(
    sessions: Any, account: uuid.UUID, *, language: str, production: bool
) -> list[dict[str, Any]]:
    """Consent state and the applicable notice per purpose, for the caller's own account only."""
    out: list[dict[str, Any]] = []
    async with UnitOfWork(sessions) as uow:
        for purpose in AI_PURPOSES:
            row = await _latest(uow.session, account, purpose)
            state = evaluate(row, purpose, production=production)
            notice = notice_for(purpose, language, production=production)
            out.append(
                {
                    "purpose": purpose,
                    "state": state,
                    "granted": state == "granted",
                    "consented": (
                        {
                            "version": row.version,
                            "language": row.language,
                            "granted_at": row.granted_at,
                        }
                        if row is not None and row.granted and row.withdrawn_at is None
                        else None
                    ),
                    "withdrawn_at": row.withdrawn_at if row is not None else None,
                    "notice": (
                        {
                            "language": notice.language,
                            "version": notice.version,
                            "content": notice.content,
                            "content_sha256": notice.content_sha256,
                            "fixture": notice.fixture,
                        }
                        if notice is not None
                        else None
                    ),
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
    language: str,
    version: str,
    ip_hash: str,
    agent: str | None,
) -> dict[str, Any]:
    """Record an affirmative grant. Idempotent: a repeat of the current grant appends nothing."""
    if purpose not in AI_PURPOSES:
        raise ValidationFailed(details={"errors": [{"field": "purpose", "reason": "unknown"}]})
    if language not in LANGUAGES:
        raise ValidationFailed(details={"errors": [{"field": "language", "reason": "unsupported"}]})
    notice = notice_for(purpose, language, production=production)
    if notice is None:
        # Production: no owner-approved notice for this purpose and language. Fail closed.
        raise AIUnavailableError(details={"reason": "approved_notice_unavailable"})
    if version != notice.version:
        raise ConsentVersionOutdatedError(details={"current_version": notice.version})
    now = clock.now()
    result: dict[str, Any]
    async with UnitOfWork(sessions) as uow:
        # Adult (18+) is the platform's single eligibility rule, not a second date-of-birth check.
        user = await _lock_account(uow.session, account, shared=False)
        if user.adult_eligibility_status not in discovery_eligibility.ADULT_ELIGIBLE_STATES:
            raise Forbidden(details={"reason": "adult_required"})
        latest = await _latest(uow.session, account, purpose)
        # A repeat of the current grant (same purpose, language and version) appends
        # nothing. A grant
        # presented in another language is a new affirmative act and binds that language.
        already = (
            latest is not None
            and evaluate(latest, purpose, production=production) == "granted"
            and latest.language == language
        )
        if already:
            result = {"purpose": purpose, "granted": True, "changed": False}
        else:
            uow.session.raw.add(
                Consent(
                    user_id=account,
                    role=None,
                    consent_type=purpose,
                    version=notice.version,
                    content_sha256=notice.content_sha256,
                    language=language,
                    # Stamped inside the account lock: stamp order equals commit order.
                    created_at=func.clock_timestamp(),
                    granted=True,
                    granted_at=now,
                    withdrawn_at=None,
                    ip_hash=ip_hash,
                    user_agent=agent,
                )
            )
            await uow.session.flush()
            result = {"purpose": purpose, "granted": True, "changed": True}
    return result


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
    result: dict[str, Any]
    async with UnitOfWork(sessions) as uow:
        await _lock_account(uow.session, account, shared=False)
        latest = await _latest(uow.session, account, purpose)
        if latest is None or not latest.granted or latest.withdrawn_at is not None:
            result = {"purpose": purpose, "granted": False, "changed": False}
        else:
            uow.session.raw.add(
                Consent(
                    user_id=account,
                    role=None,
                    consent_type=purpose,
                    version=latest.version,
                    content_sha256=latest.content_sha256,
                    language=latest.language,
                    # Stamped inside the account lock: stamp order equals commit order.
                    created_at=func.clock_timestamp(),
                    granted=False,
                    granted_at=None,
                    withdrawn_at=now,
                    ip_hash=ip_hash,
                    user_agent=agent,
                )
            )
            await uow.session.flush()
            if purpose in (PURPOSE_AI_PROCESSING, PURPOSE_VOICE_PROCESSING):
                # Text-to-speech needs both purposes, so withdrawing either invalidates the
                # account's cached audio in this same transaction (owner decision D-19-M).
                await tts_cache.invalidate_account(
                    uow.session, account=account, reason="consent_withdrawn", now=now
                )
            result = {"purpose": purpose, "granted": False, "changed": True}
    return result


__all__ = [
    "AI_PURPOSES",
    "CONSENT_OUTDATED_CODE",
    "CONSENT_REQUIRED_CODE",
    "FIXTURE_NOTICES",
    "PURPOSE_AI_PROCESSING",
    "PURPOSE_EVALUATION_RETENTION",
    "PURPOSE_VOICE_PROCESSING",
    "ConsentRequiredError",
    "ConsentVersionOutdatedError",
    "current_state",
    "evaluate",
    "grant",
    "notice_for",
    "require_granted",
    "require_state",
    "status",
    "withdraw",
]
