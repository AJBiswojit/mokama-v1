"""Server-side resolution of text that may be spoken (Prompt 19, Batch 19C-2, D-19-M).

Only registered source kinds can reach text-to-speech. A caller names a source by identity, never
by text. The text is resolved on the server, from data the caller is authorised to read.

Batch 19C-2 registers one kind: ``notification``. It speaks the frozen, reviewed rendering of the
caller's own notification in ``en``, ``hi`` or ``or``. Further kinds (job summaries, once the
owner approves the templates and native review is done) register here without changing the
engine in ``app.modules.ai.tts``. A kind that is not registered is refused.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select

from app.core.redaction import mask_phone_in_text
from app.core.uow import TransactionSession
from app.db.models.trust_ops import Notification
from app.modules.ai.sarvam.contract import PROVIDER_LANGUAGE, TTS_MAX_CHARS, AppLocale
from app.modules.ai.tts_cache import CacheSource

NOTIFICATION_KIND: Final = "notification"


class SourceRefusedError(Exception):
    """The source exists but its text may not be spoken. Returned to the caller as a fallback."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SpeakableSource:
    cache: CacheSource
    text: str
    locale: AppLocale


Resolver = Callable[[TransactionSession, uuid.UUID, uuid.UUID], Awaitable[SpeakableSource | None]]


def _speakable_text(text: str) -> str:
    """Refuse text the provider must never receive. Returned unchanged when it is acceptable."""
    if not text.strip() or len(text) > TTS_MAX_CHARS:
        raise SourceRefusedError("text_out_of_bounds")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        raise SourceRefusedError("control_characters")
    if mask_phone_in_text(text) != text:
        # A phone number in an outgoing notification text is never sent to the provider.
        raise SourceRefusedError("contains_contact_detail")
    return text


async def _notification(
    session: TransactionSession, account: uuid.UUID, source_id: uuid.UUID
) -> SpeakableSource | None:
    """The caller's own notification. Another user's notification resolves to ``None``."""
    row = (
        await session.raw.execute(
            select(Notification).where(
                Notification.id == source_id,
                Notification.user_id == account,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    if row.language not in ("en", "hi", "or"):
        raise SourceRefusedError("language_not_approved")
    if not row.rendered_title or not row.rendered_body:
        raise SourceRefusedError("no_reviewed_rendering")
    text = _speakable_text(f"{row.rendered_title.strip()}. {row.rendered_body.strip()}")
    locale = AppLocale(row.language)
    provider_language = PROVIDER_LANGUAGE[locale]
    text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return SpeakableSource(
        cache=CacheSource(
            kind=NOTIFICATION_KIND,
            source_id=row.id,
            text_sha256=text_sha256,
            locale=locale.value,
            provider_language=provider_language,
            template_version=row.template_version,
        ),
        text=text,
        locale=locale,
    )


RESOLVERS: Final[dict[str, Resolver]] = {
    NOTIFICATION_KIND: _notification,
}


async def resolve(
    session: TransactionSession, *, kind: str, account: uuid.UUID, source_id: uuid.UUID
) -> SpeakableSource | None:
    """Resolve a registered source for ``account``. Unknown kinds are refused, never guessed."""
    resolver = RESOLVERS.get(kind)
    if resolver is None:
        raise SourceRefusedError("source_kind_not_approved")
    return await resolver(session, account, source_id)


__all__ = [
    "NOTIFICATION_KIND",
    "RESOLVERS",
    "SourceRefusedError",
    "SpeakableSource",
    "resolve",
]
