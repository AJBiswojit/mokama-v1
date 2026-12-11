"""Binding candidate-eligibility policy shared by search, blasts and interests (Prompt 11).

Mandatory eligibility is established *before* ranking; a high Honour Score never
overrides a failed requirement. The database-side predicates live in
:mod:`app.modules.discovery.repository`; this module owns the policy constants
and the small pure helpers every caller shares:

* read-time effective availability (the single approved 24-hour contract);
* the Part M6 blast tier classification (block > district > other eligible
  pincode), kept separate from the E12 numeric proximity factors;
* the IST business-day windows used by the durable blast and interest quotas.

Future booking-overlap exclusion is derived from the authoritative
``booking_reservations`` slot ranges and active ``booking_assignments`` job date
spans. Those rows are owned by Prompt 12: today only synthetic contract
fixtures exist, and nothing here claims a live booking integration.
"""

from __future__ import annotations

import datetime as dt
from typing import Final
from zoneinfo import ZoneInfo

from app.modules.users.availability import (
    AVAILABILITY_TTL_SECONDS,
    availability_deadline,
    effective_available,
)

#: Account/role states that satisfy marketplace eligibility.
ACTIVE_ACCOUNT_STATUS: Final[str] = "active"
ACTIVE_ROLE_STATUS: Final[str] = "active"
ADULT_ELIGIBLE_STATES: Final[frozenset[str]] = frozenset(
    {"self_declared", "independently_verified"}
)

#: Worker profile completeness is the Prompt 05 five-step contract (five
#: independent 20-point steps); a discoverable worker has completed all five.
WORKER_PROFILE_COMPLETE: Final[int] = 100

#: The two required role-scoped notice types (Prompt 05 consent gate).
REQUIRED_NOTICE_TYPES: Final[tuple[str, ...]] = ("terms", "privacy_notice")

#: Roles whose consents gate that role's marketplace activity.
WORKER_ROLE: Final[str] = "worker"
EMPLOYER_ROLE: Final[str] = "employer"

#: Active booking-assignment states that imply a live employment conflict.
ACTIVE_ASSIGNMENT_STATES: Final[frozenset[str]] = frozenset(
    {"accepted_awaiting_funding", "booked", "in_progress"}
)

#: Interest states. ``REQUESTED`` is reserved for the Prompt 12 request
#: lifecycle and is never entered by Prompt 11.
INTEREST_ACTIVE: Final[str] = "ACTIVE"
INTEREST_WITHDRAWN: Final[str] = "WITHDRAWN"
INTEREST_REQUESTED: Final[str] = "REQUESTED"

IST = ZoneInfo("Asia/Kolkata")


def ist_day_window(now: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    """The half-open IST business-day window ``[00:00, 24:00)`` containing ``now``."""
    local = now.astimezone(IST)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + dt.timedelta(days=1)
    return start_local.astimezone(dt.UTC), end_local.astimezone(dt.UTC)


#: Part M6 blast tier precedence (selection order), distinct from the E12
#: numeric proximity factors. Values match the ``MatchTier`` column enum.
TIER_BLOCK: Final[str] = "block"
TIER_DISTRICT: Final[str] = "district"
TIER_PINCODE: Final[str] = "pincode"

TIER_ORDER: Final[tuple[str, str, str]] = (TIER_BLOCK, TIER_DISTRICT, TIER_PINCODE)


def _valid_pincode(value: str | None) -> bool:
    return value is not None and len(value) == 6 and value.isdigit()


def blast_tier(
    *,
    worker_block_id: object | None,
    worker_district_id: object | None,
    worker_pincode: str | None,
    anchor_block_id: object | None,
    anchor_district_id: object | None,
    anchor_pincode: str | None,
) -> str | None:
    """Classify a candidate into the blast tier precedence, or ``None``.

    Tier 1 same block; tier 2 same district; tier 3 the same *valid* pincode
    area outside the district. A worker who matches a pincode but is also in
    the district belongs to tier 2 (the pincode tier is defined as outside the
    district), while their E12 proximity factor is 0.7 — the two contracts are
    deliberately independent (U-4). Missing/invalid pincodes never match, and
    there is no unrestricted nationwide fallback.
    """
    if (
        worker_block_id is not None
        and anchor_block_id is not None
        and worker_block_id == anchor_block_id
    ):
        return TIER_BLOCK
    if (
        worker_district_id is not None
        and anchor_district_id is not None
        and worker_district_id == anchor_district_id
    ):
        return TIER_DISTRICT
    if (
        _valid_pincode(worker_pincode)
        and _valid_pincode(anchor_pincode)
        and worker_pincode == anchor_pincode
    ):
        return TIER_PINCODE
    return None


def in_blast_geography(
    *,
    worker_block_id: object | None,
    worker_district_id: object | None,
    worker_pincode: str | None,
    anchor_block_id: object | None,
    anchor_district_id: object | None,
    anchor_pincode: str | None,
) -> bool:
    return (
        blast_tier(
            worker_block_id=worker_block_id,
            worker_district_id=worker_district_id,
            worker_pincode=worker_pincode,
            anchor_block_id=anchor_block_id,
            anchor_district_id=anchor_district_id,
            anchor_pincode=anchor_pincode,
        )
        is not None
    )


__all__ = [
    "ACTIVE_ACCOUNT_STATUS",
    "ACTIVE_ASSIGNMENT_STATES",
    "ACTIVE_ROLE_STATUS",
    "ADULT_ELIGIBLE_STATES",
    "AVAILABILITY_TTL_SECONDS",
    "EMPLOYER_ROLE",
    "INTEREST_ACTIVE",
    "INTEREST_REQUESTED",
    "INTEREST_WITHDRAWN",
    "IST",
    "REQUIRED_NOTICE_TYPES",
    "TIER_BLOCK",
    "TIER_DISTRICT",
    "TIER_ORDER",
    "TIER_PINCODE",
    "WORKER_PROFILE_COMPLETE",
    "WORKER_ROLE",
    "availability_deadline",
    "blast_tier",
    "effective_available",
    "in_blast_geography",
    "ist_day_window",
]
