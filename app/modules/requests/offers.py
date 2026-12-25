"""The offered-terms contract: what a worker is offered, and what is accepted.

One module owns both directions so "the offer" and "the accepted snapshot" can
never drift into two implementations:

* :func:`offer_snapshot` builds the immutable terms a request carries. It is
  written **once** at request creation and never recomputed.
* :func:`acceptance_snapshot` turns that offer into the assignment snapshot. It
  copies every term verbatim and adds only acceptance-time provenance, so a
  later settings, deployment or job change cannot rewrite what was accepted.

Everything copied here is drawn from the persisted global ``jobs`` row or from
the request's own captured values. Deliberately absent: the street address, the
pincode, phone numbers and any provider reference. The snapshot is employment
terms, not a disclosure document (contact reveal is a separate, authorized stage
in :mod:`app.modules.requests.masking`).
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Final

from app.db.models.jobs import Job
from app.modules.payments.policy import FINANCIAL_KEYS

#: Version of the snapshot *format*. Bumped only when the shape changes, never
#: when a value changes: a stored version 1 snapshot stays interpretable.
SNAPSHOT_VERSION: Final[int] = 1

#: Part M M2 policy provenance recorded with every accepted booking.
POLICY_VERSION: Final[str] = "PART_M_V3_1"

#: Keys every offer snapshot contains, in a stable order. ``jsonb`` does not
#: preserve insertion order, so callers compare sets, not key order.
OFFER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "job_id",
        "job_code",
        "employer_id",
        "employer_profile_id",
        "worker_id",
        "job_version",
        "job_type",
        "classification",
        "trade_id",
        "state_id",
        "district_id",
        "block_id",
        "start_date",
        "end_date",
        "days_count",
        "start_time",
        "shift_end_time",
        "time_zone",
        "shift_slots",
        "wage_per_day_paise",
        "rate_per_hour_paise",
        "max_hours",
        "max_minutes",
        "funding_plan",
        "payment_mode",
        "policy_version",
        "offered_at",
    }
)


def _iso(value: dt.datetime | dt.date | dt.time | None) -> str | None:
    return value.isoformat() if value is not None else None


def shift_slots(job: Job) -> list[tuple[dt.datetime, dt.datetime]]:
    """Every shift of the listing as half-open UTC instants ``[start, end)``.

    Daily shifts use each employment date; an hourly job is a single day and one
    interval. There is exactly one ``start_time``/``shift_end_time`` pair in the
    schema, so no per-day variation can exist and each slot is authoritative.
    Shift end is always later on the same local date (Part M1 forbids overnight
    work and the DB CHECK enforces it), so a slot never spans a day boundary.
    """
    from app.modules.jobs.service import IST

    if job.job_type == "per_hour":
        first = dt.datetime.combine(job.start_date, job.start_time, tzinfo=IST)
        end = dt.datetime.combine(job.start_date, job.shift_end_time, tzinfo=IST)
        return [(first.astimezone(dt.UTC), end.astimezone(dt.UTC))]
    slots: list[tuple[dt.datetime, dt.datetime]] = []
    day = job.start_date
    while day <= job.end_date:
        start = dt.datetime.combine(day, job.start_time, tzinfo=IST)
        end = dt.datetime.combine(day, job.shift_end_time, tzinfo=IST)
        slots.append((start.astimezone(dt.UTC), end.astimezone(dt.UTC)))
        day += dt.timedelta(days=1)
    return slots


def first_shift_start(job: Job) -> dt.datetime:
    """The authoritative first-shift instant, as a timezone-aware UTC value."""
    return shift_slots(job)[0][0]


def max_minutes(job: Job) -> int | None:
    """Whole payable minutes for an hourly job (half-up at the minute)."""
    if job.job_type != "per_hour" or job.max_hours is None:
        return None
    return int((job.max_hours * 60).to_integral_value(rounding="ROUND_HALF_UP"))


def offer_snapshot(
    *,
    job: Job,
    worker_id: uuid.UUID,
    payment_mode: str,
    now: dt.datetime,
    financial: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the immutable offered-terms snapshot for one request."""
    slots = shift_slots(job)
    return {
        "job_id": str(job.id),
        "job_code": job.code,
        "employer_id": str(job.employer_id),
        "employer_profile_id": str(job.employer_profile_id),
        "worker_id": str(worker_id),
        "job_version": int(job.version),
        "job_type": job.job_type,
        # Employment classification (Part M2 wording) tracks the pay shape.
        "classification": "daily" if job.job_type == "per_day" else "hourly",
        "trade_id": str(job.trade_id),
        "state_id": str(job.state_id),
        "district_id": str(job.district_id),
        "block_id": str(job.block_id),
        "start_date": job.start_date.isoformat(),
        "end_date": job.end_date.isoformat(),
        "days_count": job.days_count,
        "start_time": _iso(job.start_time),
        "shift_end_time": _iso(job.shift_end_time),
        "time_zone": job.time_zone,
        "shift_slots": [
            {"start": start.isoformat(), "end": end.isoformat()} for start, end in slots
        ],
        "wage_per_day_paise": job.wage_per_day_paise,
        "rate_per_hour_paise": job.rate_per_hour_paise,
        "max_hours": str(job.max_hours) if job.max_hours is not None else None,
        "max_minutes": max_minutes(job),
        "funding_plan": job.funding_plan,
        "payment_mode": payment_mode,
        "policy_version": POLICY_VERSION,
        "offered_at": now.isoformat(),
        **(financial or {}),
    }


def acceptance_snapshot(
    offer: dict[str, Any],
    *,
    accepted_at: dt.datetime,
    request_id: uuid.UUID,
    payment_mode: str,
) -> dict[str, Any]:
    """Turn the offered terms into the immutable accepted-terms snapshot.

    Every business term is copied unchanged. Acceptance only adds provenance:
    when the acceptance happened, which request it answered, and the confirmed
    payment mode (which must equal the offered one — checked by the caller).
    """
    snapshot = {key: offer[key] for key in OFFER_KEYS | FINANCIAL_KEYS if key in offer}
    snapshot["payment_mode"] = payment_mode
    snapshot["accepted_at"] = accepted_at.isoformat()
    snapshot["request_id"] = str(request_id)
    snapshot["snapshot_version"] = SNAPSHOT_VERSION
    return snapshot


def verify_offer_matches_job(offer: dict[str, Any], job: Job) -> str | None:
    """Return a mismatch reason when the offer no longer describes ``job``.

    Acceptance re-checks the *live* row so a stale or tampered offer cannot
    establish terms the worker never actually saw. An unchanged job with a newer
    version is accepted: Prompt 10 refuses every edit while a request exists, so
    a revision bump alone means a lifecycle transition, not changed terms.
    """
    checks: tuple[tuple[str, Any, Any], ...] = (
        ("job_id", offer.get("job_id"), str(job.id)),
        ("employer_id", offer.get("employer_id"), str(job.employer_id)),
        ("job_code", offer.get("job_code"), job.code),
        ("trade_id", offer.get("trade_id"), str(job.trade_id)),
        ("job_type", offer.get("job_type"), job.job_type),
        ("start_date", offer.get("start_date"), job.start_date.isoformat()),
        ("end_date", offer.get("end_date"), job.end_date.isoformat()),
        ("start_time", offer.get("start_time"), _iso(job.start_time)),
        ("shift_end_time", offer.get("shift_end_time"), _iso(job.shift_end_time)),
        ("time_zone", offer.get("time_zone"), job.time_zone),
        ("wage_per_day_paise", offer.get("wage_per_day_paise"), job.wage_per_day_paise),
        ("rate_per_hour_paise", offer.get("rate_per_hour_paise"), job.rate_per_hour_paise),
        (
            "max_hours",
            offer.get("max_hours"),
            str(job.max_hours) if job.max_hours is not None else None,
        ),
        ("funding_plan", offer.get("funding_plan"), job.funding_plan),
    )
    for name, offered_value, live_value in checks:
        if offered_value != live_value:
            return f"offer_{name}_mismatch"
    return None


__all__ = [
    "OFFER_KEYS",
    "POLICY_VERSION",
    "SNAPSHOT_VERSION",
    "acceptance_snapshot",
    "first_shift_start",
    "max_minutes",
    "offer_snapshot",
    "shift_slots",
    "verify_offer_matches_job",
]
