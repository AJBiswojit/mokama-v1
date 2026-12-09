"""Approved notification channel selection and preference defaults."""

from __future__ import annotations

from collections.abc import Mapping

from app.modules.notifications.catalogue import ADMIN_ONLY_TYPES

SUPPORTED_CHANNELS: frozenset[str] = frozenset({"in_app", "sms", "whatsapp", "email"})
CRITICAL_SMS_TYPES: frozenset[str] = frozenset(
    {
        "funding_needed",
        "payment_released",
        "no_show_declared",
        "dispute_decided",
        "account_approved",
        "account_rejected",
    }
)
EMAIL_RECEIPT_TYPES: frozenset[str] = frozenset({"payment_released", "refund_issued"})
MANDATORY_SECURITY_TYPES: frozenset[str] = frozenset({"recovery_old_phone_notice"})


class UnsupportedAudienceError(ValueError):
    """An admin-only event cannot be materialized into a user inbox."""


def effective_channels(
    notification_type: str,
    preferences: Mapping[tuple[str, str], bool],
    *,
    email_verified: bool,
) -> tuple[str, ...]:
    """Apply one central policy; absent external-channel consent means disabled."""
    if notification_type in ADMIN_ONLY_TYPES:
        raise UnsupportedAudienceError("admin-only notification has no user recipient")
    selected = ["in_app"]
    if notification_type in MANDATORY_SECURITY_TYPES or (
        notification_type in CRITICAL_SMS_TYPES
        and preferences.get(("sms", notification_type), False)
    ):
        selected.append("sms")
    if preferences.get(("whatsapp", notification_type), False):
        selected.append("whatsapp")
    if (
        notification_type in EMAIL_RECEIPT_TYPES
        and email_verified
        and preferences.get(("email", notification_type), False)
    ):
        selected.append("email")
    return tuple(selected)
