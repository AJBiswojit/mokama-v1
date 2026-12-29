"""Typed, versioned notification templates and immutable rendering snapshots."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from app.core.i18n import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES, normalise_language

TEMPLATE_VERSION: Final[int] = 1
ADMIN_ONLY_TYPES: Final[frozenset[str]] = frozenset(
    {
        "approval_overdue",
        "dispute_sla_24h",
        "dispute_sla_48h",
        "dispute_overdue",
        "stuck_payment",
        "reconciliation_mismatch",
        # Prompt 09: terminal scheduler failure alert (approved decision e).
        "scheduler_action_failed",
    }
)
REQUIRED_TYPES: Final[frozenset[str]] = frozenset(
    {
        "request_received",
        "request_accepted",
        "request_rejected",
        "request_expired",
        "funding_needed",
        "funding_reminder",
        "funding_expired",
        "booking_funded",
        "worker_arrived",
        "arrival_auto_confirmed",
        "work_finished_review_started",
        "approval_reminder",
        "work_auto_approved",
        "payment_released",
        "payment_failed_needs_action",
        "refund_issued",
        "no_show_reminder",
        "no_show_declared",
        "job_cancelled",
        "job_expired",
        "cancellation_compensation",
        "wage_proposal_received",
        "wage_proposal_decided",
        "early_finish_requested",
        "early_finish_decided",
        "dispute_raised",
        "dispute_response_due",
        "dispute_decided",
        "dispute_message",
        "hold_expiry_warning",
        "account_approved",
        "account_rejected",
        "account_suspended",
        "honour_changed",
        "payout_kyc_status",
        "match_blast_new_job",
        "interest_received",
        # Prompt 11: the delayed batched summary for interest occurrences beyond
        # the first three inside one ten-minute job window (U-10).
        "interest_batch_summary",
        # Prompt 12: a withdrawn offer is its own honest outcome. Reusing
        # ``request_rejected`` would tell the worker they declined work they
        # never answered.
        "request_withdrawn",
        # Prompt 12: an unanswered request that expires reopens the listing. The
        # message describes the reopening, never a cancellation.
        "job_reopened",
        "external_payment_update",
    }
    | ADMIN_ONLY_TYPES
)
# These types correspond to existing recovery/profile review events and the
# Prompt 08 honour appeal decision. They are not general workflow producers and
# intentionally accept only typed, allowlisted parameters.
INTEGRATION_TYPES: Final[frozenset[str]] = frozenset(
    {
        "verification_document_decided",
        "profile_change_decided",
        "recovery_review_rejected",
        "recovery_completed",
        "recovery_old_phone_notice",
        "honour_appeal_decided",
    }
)
ALL_TYPES: Final[frozenset[str]] = REQUIRED_TYPES | INTEGRATION_TYPES
#: Suspended-account read-back projection (Prompt 18 owner decision): a
#: suspended user who re-authenticates into a restricted session may read
#: only these already-earned rights / mandatory account-security notices.
#: The mapping is positive and closed — solicitation, discovery, matching
#: and live-work negotiation types are absent, and any future catalogue
#: addition stays invisible until a human allowlists it here. No admin-only
#: type is ever user-addressable, so none appears below.
SUSPENDED_READABLE_TYPES: Final[frozenset[str]] = frozenset(
    {
        # Suspension and account standing/security decisions.
        "account_suspended",
        "account_approved",
        "account_rejected",
        "recovery_completed",
        "recovery_old_phone_notice",
        "recovery_review_rejected",
        "verification_document_decided",
        "profile_change_decided",
        # Earned wages and existing payment obligations (money outcomes,
        # external-payment declarations/responses, compensation).
        "payment_released",
        "payment_failed_needs_action",
        "refund_issued",
        "cancellation_compensation",
        "external_payment_update",
        "payout_kyc_status",
        "hold_expiry_warning",
        "booking_funded",
        # Concluded booking outcomes for existing contracts.
        "job_cancelled",
        "job_expired",
        # Existing dispute/complaint updates.
        "dispute_raised",
        "dispute_response_due",
        "dispute_decided",
        "dispute_message",
        # Honour standing and appeal outcomes.
        "honour_changed",
        "honour_appeal_decided",
    }
)
#: One message communicates both the appeal outcome and any score correction.
APPEAL_DECISION_STATES: Final[frozenset[str]] = frozenset({"approved", "rejected"})
EXTERNAL_PAYMENT_UPDATE_KINDS: Final[frozenset[str]] = frozenset(
    {"declared", "partially_confirmed", "fully_confirmed", "contested", "expired", "due"}
)
EXTERNAL_PAYMENT_UPDATE_LABELS: Final[dict[str, dict[str, str]]] = {
    "en": {
        "declared": "A declaration is waiting for the other participant's response.",
        "partially_confirmed": "A declaration was partly confirmed; some balance remains recorded.",
        "fully_confirmed": "A declaration was confirmed; no outstanding balance remains recorded.",
        "contested": "A declaration was contested. The record is frozen; no amount was added.",
        "expired": "A declaration expired without a recorded confirmation.",
        "due": "Approved wages are now due outside the app and stay outstanding until confirmed.",
    },
    "hi": {
        "declared": "भुगतान घोषणा दूसरे पक्ष की प्रतिक्रिया की प्रतीक्षा में है।",
        "partially_confirmed": "भुगतान घोषणा की आंशिक पुष्टि हुई; कुछ बकाया दर्ज है।",
        "fully_confirmed": "भुगतान घोषणा की पुष्टि हुई; कोई बकाया दर्ज नहीं है।",
        "contested": "भुगतान घोषणा पर आपत्ति हुई। रिकॉर्ड स्थगित है; कोई राशि नहीं जोड़ी गई।",
        "expired": "भुगतान घोषणा बिना दर्ज पुष्टि के समाप्त हो गई।",
        "due": "स्वीकृत मजदूरी अब ऐप के बाहर देय है; पुष्टि होने तक बकाया दर्ज रहेगा।",
    },
    "or": {
        "declared": "ଅର୍ଥପ୍ରଦାନ ଘୋଷଣା ଅନ୍ୟ ପକ୍ଷର ଉତ୍ତର ଅପେକ୍ଷାରେ ଅଛି।",
        "partially_confirmed": "ଅର୍ଥପ୍ରଦାନ ଘୋଷଣାର ଆଂଶିକ ପୁଷ୍ଟି ହୋଇଛି; କିଛି ବାକି ରହିଛି।",
        "fully_confirmed": "ଅର୍ଥପ୍ରଦାନ ଘୋଷଣା ପୁଷ୍ଟି ହୋଇଛି; କୌଣସି ବକେୟା ରେକର୍ଡ ହୋଇନାହିଁ।",
        "contested": "ଅର୍ଥପ୍ରଦାନ ଘୋଷଣାକୁ ବିବାଦ କରାଯାଇଛି। ରେକର୍ଡ ସ୍ଥଗିତ; କୌଣସି ରାଶି ଯୋଡ଼ାଯାଇନାହିଁ।",
        "expired": "ଅର୍ଥପ୍ରଦାନ ଘୋଷଣା ବିନା ଦର୍ଜା ହୋଇଥିବା ପୁଷ୍ଟିରେ ମেয়ାଦ ଶେଷ ହୋଇଛି।",
        "due": "ଅନୁମୋଦିତ ମଜୁରି ଏବେ ଆପ୍ ବାହାରେ ଦେୟ; ନିଶ୍ଚିତ ନହେବା ପର୍ଯ୍ୟନ୍ତ ବାକି ରେକର୍ଡ ହୋଇ ରହିବ।",
    },
}
PARAMETER_SCHEMAS: Final[dict[str, dict[str, type[str] | type[int]]]] = {
    notification_type: {} for notification_type in ALL_TYPES
}
#: Prompt 10 distinguishes an employer cancellation from a system expiry. Both
#: carry the origin so one message can never describe an automatic expiry as an
#: employer-initiated cancellation (or the reverse).
for _type in ("job_cancelled", "job_expired"):
    PARAMETER_SCHEMAS[_type] = {"origin": str}
ORIGIN_LABELS: Final[dict[str, dict[str, str]]] = {
    "en": {"employer": "cancelled by you", "expiry": "expired automatically"},
    "hi": {"employer": "आपके द्वारा रद्द", "expiry": "स्वतः समाप्त"},
    "or": {"employer": "ଆପଣଙ୍କ ଦ୍ୱାରା ବାତିଲ", "expiry": "ସ୍ୱୟଂ ଅବସାନ"},
}
ORIGIN_VALUES: Final[frozenset[str]] = frozenset(ORIGIN_LABELS["en"])
PARAMETER_SCHEMAS["external_payment_update"] = {"update_kind": str}
for _type in ("account_approved", "account_rejected"):
    PARAMETER_SCHEMAS[_type] = {"role": str}
PARAMETER_SCHEMAS["honour_appeal_decided"] = {"state": str}
#: Prompt 11 batch summary carries only the count of additional occurrences.
PARAMETER_SCHEMAS["interest_batch_summary"] = {"count": int}
ROLE_LABELS: Final[dict[str, dict[str, str]]] = {
    "en": {"worker": "worker", "employer": "employer"},
    "hi": {"worker": "कर्मचारी", "employer": "नियोक्ता"},
    "or": {"worker": "କର୍ମୀ", "employer": "ନିଯୁକ୍ତିଦାତା"},
}
STATE_LABELS: Final[dict[str, dict[str, str]]] = {
    "en": {"approved": "approved", "rejected": "rejected"},
    "hi": {"approved": "स्वीकृत", "rejected": "अस्वीकृत"},
    "or": {"approved": "ଅନୁମୋଦିତ", "rejected": "ନାକଚ ହୋଇଛି"},
}


class TemplateProcessingError(ValueError):
    """An unknown, incomplete, or unsafe template event must not be acknowledged."""


@dataclass(frozen=True, slots=True)
class RenderedTemplate:
    notification_type: str
    language: str
    version: int
    title_code: str
    body_code: str
    title: str
    body: str


@lru_cache(maxsize=1)
def catalogues() -> dict[str, dict[str, Any]]:
    root = Path(__file__).parent / "templates"
    loaded: dict[str, dict[str, Any]] = {}
    for language in SUPPORTED_LANGUAGES:
        path = root / f"{language}.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TemplateProcessingError(
                f"notification catalogue unavailable: {language}"
            ) from exc
        if not isinstance(value, dict) or value.get("version") != TEMPLATE_VERSION:
            raise TemplateProcessingError(f"notification catalogue version mismatch: {language}")
        templates = value.get("templates")
        if not isinstance(templates, dict) or not REQUIRED_TYPES.issubset(templates):
            raise TemplateProcessingError(f"notification catalogue incomplete: {language}")
        loaded[language] = templates
    return loaded


def render_template(
    notification_type: str, language: str | None, params: dict[str, Any] | None = None
) -> RenderedTemplate:
    """Validate a typed parameter map and freeze localized rendered content."""
    if notification_type not in ALL_TYPES:
        raise TemplateProcessingError("unknown notification template")
    supplied = params or {}
    schema = PARAMETER_SCHEMAS[notification_type]
    if set(supplied) != set(schema):
        raise TemplateProcessingError("notification template parameters do not match schema")
    for key, expected_type in schema.items():
        value = supplied[key]
        if type(value) is not expected_type:
            raise TemplateProcessingError(f"invalid notification parameter: {key}")
        if isinstance(value, str) and (
            len(value) > 160 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value)
        ):
            raise TemplateProcessingError(f"invalid notification parameter: {key}")
        if key == "role" and value not in {"worker", "employer"}:
            raise TemplateProcessingError("notification role parameter is not allowlisted")
        if key == "state" and value not in APPEAL_DECISION_STATES:
            raise TemplateProcessingError("notification state parameter is not allowlisted")
        if key == "origin" and value not in ORIGIN_VALUES:
            raise TemplateProcessingError("notification origin parameter is not allowlisted")
        if key == "update_kind" and value not in EXTERNAL_PAYMENT_UPDATE_KINDS:
            raise TemplateProcessingError("external payment update kind is not allowlisted")

    resolved_language = normalise_language(language)
    catalog = catalogues()
    template = catalog.get(resolved_language, {}).get(notification_type)
    if template is None:
        resolved_language = DEFAULT_LANGUAGE
        template = catalog[DEFAULT_LANGUAGE].get(notification_type)
    if not isinstance(template, dict):
        raise TemplateProcessingError("notification template is missing")
    title, body = template.get("title"), template.get("body")
    if not isinstance(title, str) or not isinstance(body, str) or not title or not body:
        raise TemplateProcessingError("notification template is invalid")
    placeholders = set(re.findall(r"\{([a-z][a-z0-9_]*)\}", title + body))
    if placeholders != set(schema):
        raise TemplateProcessingError("template placeholders do not match parameter allowlist")
    safe_values = {
        key: (
            ROLE_LABELS[resolved_language][value]
            if key == "role"
            else (
                STATE_LABELS[resolved_language][value]
                if key == "state"
                else (
                    ORIGIN_LABELS[resolved_language][value]
                    if key == "origin"
                    else (
                        EXTERNAL_PAYMENT_UPDATE_LABELS[resolved_language][value]
                        if key == "update_kind"
                        else str(value)
                    )
                )
            )
        )
        for key, value in supplied.items()
    }

    def interpolate(text: str) -> str:
        rendered = re.sub(
            r"\{([a-z][a-z0-9_]*)\}",
            lambda match: safe_values[match.group(1)],
            text,
        )
        if "{" in rendered or "}" in rendered:
            raise TemplateProcessingError("unapproved template expression")
        return rendered

    title, body = interpolate(title), interpolate(body)
    return RenderedTemplate(
        notification_type=notification_type,
        language=resolved_language,
        version=TEMPLATE_VERSION,
        title_code=f"notification.{notification_type}.title",
        body_code=f"notification.{notification_type}.body",
        title=title,
        body=body,
    )


def validate_catalogue_completeness() -> None:
    """Build gate: all 39 contract entries and integration entries in all locales."""
    sample_values = {
        "role": "worker",
        "state": "approved",
        "origin": "employer",
        "count": 1,
        "update_kind": "declared",
    }
    for language, templates in catalogues().items():
        missing = ALL_TYPES - templates.keys()
        if missing:
            raise TemplateProcessingError(
                f"notification catalogue {language} missing {sorted(missing)}"
            )
        for notification_type in ALL_TYPES:
            params = {key: sample_values[key] for key in PARAMETER_SCHEMAS[notification_type]}
            render_template(notification_type, language, params)
