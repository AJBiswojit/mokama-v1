"""Candidate privacy masking (Prompt 11 §20 privacy/log tests, U-12).

Candidate representations contain only the approved public allowlist:
identity, the approved public name, the public photo representation (never
storage keys), district/block display names, active trades with the primary
marker, experience, Honour score and label, completed-jobs count and effective
availability. Denylist targets — phone, full address, pincode, dates of birth,
gender, government identifiers, verification evidence, risk flags, recovery
information, rejection response data, no-response data and administrative
notes — never enter these dictionaries, and structlog logs carry none of them.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from app.modules.discovery.repository import CandidateRow
from app.modules.users.availability import effective_available


def candidate_public(
    row: CandidateRow,
    *,
    area: dict[str, str],
    trades: list[tuple[Any, str | None, bool]],
    now: dt.datetime,
) -> dict[str, Any]:
    """The employer-visible candidate representation (allowlist only)."""
    return {
        "worker_user_id": str(row.user_id),
        "display_name": row.full_name,
        # The approved photo reference only: never storage keys, checksums or
        # provider paths (U-12). No cross-user photo delivery exists yet.
        "photo": (
            {"photo_file_id": str(row.photo_file_id)} if row.photo_file_id is not None else None
        ),
        "area": {
            "district": area.get("district"),
            "block": area.get("block"),
        },
        "trades": [
            {
                "trade_id": str(trade_id),
                "name": name,
                "is_primary": is_primary,
            }
            for trade_id, name, is_primary in trades
        ],
        "experience_years": row.experience_years,
        "honour": {
            "score": row.honour_score,
            "label": row.honour_label,
        },
        "jobs_completed": row.jobs_completed,
        "is_available": effective_available(
            is_available=row.is_available,
            available_updated_at=row.available_updated_at,
            now=now,
        ),
    }


__all__ = ["candidate_public"]
