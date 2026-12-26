"""Request-stage privacy: explicit allowlists, no premature disclosure (Part M7).

Three rules hold this module together:

1. **Allowlists only.** Every projection is an explicit dictionary built field by
   field. A caller can never serialize an ORM object through here, so a later
   column cannot leak by default.
2. **Authorization is a relationship, not a status string.** A phone number is
   reachable only through the authoritative ``booking_assignments`` row, and only
   while that assignment is ``booked`` or ``in_progress``. A request that is
   pending, rejected, withdrawn or expired discloses nothing contact-like.
3. **Historical records stay honest.** Completed and cancelled assignments keep
   their wage, dates and snapshot, but their *current* contact details are not
   re-revealed by a request read path.

Deliberately never projected: phone numbers before the authorized stage, exact
address or pincode, verification evidence, government identifiers, recovery
information, risk flags, internal administrative notes and provider metadata.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Final

from app.db.models.jobs import Job, JobRequest

#: States in which the authoritative assignment authorizes contact reveal.
CONTACT_REVEAL_ASSIGNMENT_STATES: Final[frozenset[str]] = frozenset({"booked", "in_progress"})

#: Prefix of every contact field. Their presence is itself an allowlist decision:
#: the read path never adds these keys unless a live assignment authorizes it.
CONTACT_FIELDS: Final[tuple[str, ...]] = ("contact_phone", "contact_reveal_for")

#: Keys a request projection may ever contain. Tests assert this is exact.
REQUEST_PROJECTION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "job_id",
        "job_code",
        "job_title",
        "direction",
        "status",
        "effective_status",
        "is_actionable",
        "source",
        "sent_at",
        "expires_at",
        "responded_at",
        "response_seconds",
        "worker_id",
        "employer_id",
        "offer",
        "payment_mode",
        "assignment",
        "contact_phone",
        "contact_reveal_for",
    }
)

#: Placeholder for a worker's own name in the employer's view.
WORKER_LABEL: Final[str] = "Worker"


def _iso(value: dt.datetime | dt.date | dt.time | None) -> str | None:
    return value.isoformat() if value is not None else None


def effective_status(request: JobRequest, *, now: dt.datetime) -> str:
    """Persisted status, or ``EXPIRED`` when the deadline passed unprocessed.

    Read-time expiry is authoritative (Part M1: ``now >= expires_at`` means
    expired even when the scheduler is late). The read path reports this; it
    never commits it, which is the handler's job.
    """
    if request.status == "PENDING" and now >= request.expires_at:
        return "EXPIRED"
    return request.status


def is_actionable(request: JobRequest, *, now: dt.datetime) -> bool:
    """Whether the worker can still respond *and* the deadline has not passed."""
    return request.status == "PENDING" and now < request.expires_at


def offer_view(offer: dict[str, Any] | None, *, payment_mode: str | None) -> dict[str, Any] | None:
    """The disclosed offer, limited to terms a participant may see.

    The snapshot itself is already contact-free; the projection is explicit so a
    future key added to the snapshot cannot appear here without a decision.
    """
    if offer is None:
        return None
    allowed = (
        "job_code",
        "job_type",
        "classification",
        "start_date",
        "end_date",
        "days_count",
        "start_time",
        "shift_end_time",
        "time_zone",
        "wage_per_day_paise",
        "rate_per_hour_paise",
        "max_hours",
        "max_minutes",
        "funding_plan",
        "policy_version",
        "offered_at",
        "funding_plan_effective",
        "worker_commission_bps",
        "platform_fee_bps",
        "platform_fee_payer",
        "gateway_fee_payer",
        "cancel_free_window_hours",
        "cancel_late_comp_pct",
        "cancel_after_arrival_pct",
        "funding_window_seconds",
        "funding_cutoff_before_start_seconds",
    )
    view = {key: offer.get(key) for key in allowed}
    view["payment_mode"] = payment_mode
    view["job_version"] = offer.get("job_version")
    return view


def assignment_view(
    *,
    assignment_status: str,
    payment_mode: str,
    terms: dict[str, Any] | None,
    accepted_at: dt.datetime,
) -> dict[str, Any]:
    """The participant-visible commitment summary (never provider internals)."""
    terms = terms or {}
    return {
        "status": assignment_status,
        "payment_mode": payment_mode,
        "accepted_at": _iso(accepted_at),
        "booking_mode": "RECORD_ONLY" if payment_mode == "RECORD_ONLY" else "ESCROW",
        "funded": assignment_status in {"booked", "in_progress", "completed"}
        if payment_mode == "ESCROW"
        else None,
        "wage_per_day_paise": terms.get("wage_per_day_paise"),
        "rate_per_hour_paise": terms.get("rate_per_hour_paise"),
        "max_minutes": terms.get("max_minutes"),
        "start_date": terms.get("start_date"),
        "end_date": terms.get("end_date"),
        "time_zone": terms.get("time_zone"),
    }


def request_projection(
    request: JobRequest,
    *,
    job: Job | None,
    direction: str,
    now: dt.datetime,
    offer: dict[str, Any] | None = None,
    assignment: dict[str, Any] | None = None,
    contact_phone: str | None = None,
    contact_reveal_for: str | None = None,
) -> dict[str, Any]:
    """One allowlisted request row for an authorized participant.

    ``contact_phone`` is only ever supplied by the service after it has proved a
    live authorized assignment; it defaults to ``None`` and its key is omitted
    entirely when absent, so a masking bug cannot be masked by an empty string.
    """
    effective = effective_status(request, now=now)
    data: dict[str, Any] = {
        "id": str(request.id),
        "job_id": str(request.job_id),
        "job_code": job.code if job is not None else None,
        "job_title": job.title if job is not None else None,
        "direction": direction,
        "status": request.status,
        "effective_status": effective,
        "is_actionable": effective == "PENDING" and is_actionable(request, now=now),
        "source": request.source,
        "sent_at": _iso(request.sent_at),
        "expires_at": _iso(request.expires_at),
        "responded_at": _iso(request.responded_at),
        "response_seconds": request.response_seconds,
        "worker_id": str(request.worker_id),
        "employer_id": str(request.employer_id),
        "offer": offer_view(
            offer if offer is not None else request.offer_snapshot,
            payment_mode=request.payment_mode,
        ),
        "payment_mode": request.payment_mode,
        "assignment": assignment,
    }
    if contact_phone is not None and contact_reveal_for is not None:
        data["contact_phone"] = contact_phone
        data["contact_reveal_for"] = contact_reveal_for
    return data


__all__ = [
    "CONTACT_FIELDS",
    "CONTACT_REVEAL_ASSIGNMENT_STATES",
    "REQUEST_PROJECTION_KEYS",
    "WORKER_LABEL",
    "assignment_view",
    "effective_status",
    "is_actionable",
    "offer_view",
    "request_projection",
]
