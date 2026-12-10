"""Role- and state-aware job presentation (explicit field allowlists only).

Part M and Prompt 10 binding privacy rules:

* A job listing is public *information* for eligible workers only through the
  Prompt 11 feed, which does not exist yet. Until then the only reader of a job
  beyond its employer is an authenticated worker asking for one specific job.
* The **exact address is never disclosed** to a non-owner. Before a booking
  exists it would identify a household; after one, disclosure belongs to the
  owning booking/workflow prompt that holds the authoritative assignment.
* **Phone numbers are never returned by any job endpoint.** No contact field is
  projected, so no masking bug can leak one.
* Moderation fields (internal scheduler payloads, hidden flags) and employer
  verification evidence are never exposed.
* ``is_hidden`` jobs are visible only to their owner.

Masking returns plain allowlisted dictionaries. A caller can never serialize an
ORM object through this module, so a later schema column cannot leak by default.
"""

from __future__ import annotations

import datetime as dt
import enum
from typing import Any, Final

from app.db.models.jobs import Job

#: Fields every authorized non-owner reader may see for a visible job.
PUBLIC_JOB_FIELDS: Final[tuple[str, ...]] = (
    "id",
    "code",
    "title",
    "description",
    "job_type",
    "trade_id",
    "start_date",
    "end_date",
    "start_time",
    "shift_end_time",
    "time_zone",
    "wage_per_day_paise",
    "days_count",
    "rate_per_hour_paise",
    "max_hours",
    "state_id",
    "district_id",
    "block_id",
    # Area level only: the block, never the street address or pincode.
    "area",
    "workers_needed",
    "status",
    "funding_plan",
    "created_at",
)


class Audience(enum.StrEnum):
    """Who is reading, resolved from the principal and the database."""

    OWNER = "owner"
    WORKER = "worker"
    OTHER = "other"


def _area(job: Job, names: dict[str, str] | None) -> dict[str, Any]:
    """Block-level area only, with the localized names when available."""
    return {
        "block_id": str(job.block_id),
        "district_id": str(job.district_id),
        "state_id": str(job.state_id),
        "block_name": (names or {}).get("block"),
        "district_name": (names or {}).get("district"),
        "state_name": (names or {}).get("state"),
        "precision": "block",
    }


def _iso(value: dt.datetime | dt.date | dt.time | None) -> str | None:
    return value.isoformat() if value is not None else None


def project(
    job: Job,
    *,
    audience: Audience,
    names: dict[str, str] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Return the allowlisted projection for ``audience``.

    The owner additionally sees their own operational and lifecycle fields.
    Nobody sees the exact address, a phone number, verification evidence, a
    provider reference or a scheduler payload through this function.
    """
    data: dict[str, Any] = {
        "id": str(job.id),
        "code": job.code,
        "title": job.title,
        "description": job.description,
        "job_type": job.job_type,
        "trade_id": str(job.trade_id),
        "start_date": _iso(job.start_date),
        "end_date": _iso(job.end_date),
        "start_time": _iso(job.start_time),
        "shift_end_time": _iso(job.shift_end_time),
        "time_zone": job.time_zone,
        "wage_per_day_paise": job.wage_per_day_paise,
        "days_count": job.days_count,
        "rate_per_hour_paise": job.rate_per_hour_paise,
        "max_hours": str(job.max_hours) if job.max_hours is not None else None,
        "workers_needed": job.workers_needed,
        "status": job.status,
        "funding_plan": job.funding_plan,
        "area": _area(job, names),
        "created_at": _iso(job.created_at),
    }
    if audience is Audience.OWNER:
        data.update(
            {
                # Owner-side operational fields. ``address_text``/``pincode`` are
                # the employer's own data, not a disclosure to a third party.
                # Moderation state is an employer/operator concern; a reader who
                # can see the job already knows it is not hidden.
                "is_hidden": job.is_hidden,
                "employer_id": str(job.employer_id),
                "address_text": job.address_text,
                "pincode": job.pincode,
                "version": job.version,
                "cancelled_by": job.cancelled_by,
                "cancelled_at": _iso(job.cancelled_at),
                "cancel_reason": job.cancel_reason,
                "last_activity_at": _iso(job.last_activity_at),
                "visibility_expires_at": _iso(job.visibility_expires_at),
            }
        )
    return data


def history_event(event: Any) -> dict[str, Any]:
    """Allowlisted status-history row; ``meta`` stays bounded and safe."""
    return {
        "from_status": event.from_status,
        "to_status": event.to_status,
        "actor_type": event.actor_type,
        "reason": event.reason,
        "occurred_at": _iso(event.created_at),
        "details": event.meta or {},
    }


__all__ = ["PUBLIC_JOB_FIELDS", "Audience", "history_event", "project"]
