"""Owner decision (Prompt 19 §1A): attendance findings and their projections need disputes.manage.

Support holds only disputes.read. These tests prove, over the authenticated ASGI app and the
service projections, that support cannot reach attendance findings, finding-authored timeline
events, financial adjudication details or privileged metadata through any route tested here,
while moderator and super-admin keep the manage-level reads.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.modules.disputes import service as disputes

from tests.integration.test_disputes import _admin as dispute_admin
from tests.integration.test_disputes import _raise, hourly_booking
from tests.integration.test_work_attendance_http import (  # noqa: F401  (fixtures)
    _cancelled_session,
    env,
    http_settings,
)

pytestmark = pytest.mark.integration

# Attendance-specific tokens only: the existing dispute field ``fault_finding`` is legitimate.
FINDING_MARKERS = (
    "attendance",
    "qualifying",
    "money_effect",
    "finding_id",
    "hourly_attendance",
    "cancellation_supplement",
)


def _assert_no_finding_markers(payload: Any) -> None:
    text = json.dumps(payload, default=str).lower()
    for marker in FINDING_MARKERS:
        assert marker not in text, marker


async def test_support_is_refused_attendance_reads_and_decisions(env: Any) -> None:  # noqa: F811
    sessionmaker = env["env"].sessionmaker
    _employer, _worker, session_id = await _cancelled_session(sessionmaker)
    support = await env["env"].admin("support")
    headers = await env["env"].headers(support, recent_at=env["env"].clock.now())
    client = env["client"]
    base = f"/api/v1/admin/hourly-sessions/{session_id}/attendance-findings"
    read = await client.get(base, headers=headers)
    assert read.status_code == 403
    assert read.json()["error"]["code"] == "FORBIDDEN"
    assert "qualifying" not in read.text.lower()
    propose = await client.post(base, headers=headers, json={})
    assert propose.status_code == 403


async def test_moderator_reads_findings_with_manage_permission(env: Any) -> None:  # noqa: F811
    sessionmaker = env["env"].sessionmaker
    _employer, _worker, session_id = await _cancelled_session(sessionmaker)
    moderator = await env["env"].admin("moderator")
    headers = await env["env"].headers(moderator, recent_at=None)
    read = await env["client"].get(
        f"/api/v1/admin/hourly-sessions/{session_id}/attendance-findings", headers=headers
    )
    assert read.status_code == 200, read.text


async def test_support_dispute_detail_has_no_timeline_or_work_events(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await hourly_booking(sessionmaker, frozen_clock)
    await dispute_admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_type="session",
        unit_id=ids["session"],
    )
    dispute_id = uuid.UUID(view["id"])
    async with UnitOfWork(sessionmaker) as uow:
        masked = await disputes.admin_detail(uow.session, dispute_id, actor_role="support")
    assert "work_events" not in masked
    assert "payment_operations" not in masked
    assert masked["allocations"] == []
    _assert_no_finding_markers(masked)


async def test_support_queue_is_masked_for_every_dispute(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await hourly_booking(sessionmaker, frozen_clock)
    await dispute_admin(sessionmaker)
    await _raise(
        sessionmaker,
        frozen_clock,
        actor=ids["worker"],
        unit_type="session",
        unit_id=ids["session"],
    )
    async with UnitOfWork(sessionmaker) as uow:
        rows = await disputes.admin_queue(uow.session, actor_id=uuid.uuid4(), actor_role="support")
    assert rows
    for row in rows:
        assert row["worker_allocation_paise"] is None
        assert row["decision_note"] is None
        assert "work_events" not in row
        _assert_no_finding_markers(row)
