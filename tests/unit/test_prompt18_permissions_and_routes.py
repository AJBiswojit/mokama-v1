"""Unit tests for Prompt 18 RBAC permissions, route registration, and schemas."""

from __future__ import annotations

import uuid

import pytest
from app.core.errors import Forbidden
from app.modules.admin_auth.permissions import (
    AUDIT_READ,
    DASHBOARD_READ,
    DATA_REQUESTS_MANAGE,
    DATA_REQUESTS_READ,
    JOBS_FORCE_CLOSE,
    JOBS_READ,
    RISK_MANAGE,
    RISK_READ,
    ROLE_PERMISSIONS,
    USERS_DELETE,
    USERS_MODERATE,
    USERS_READ,
    require,
)
from app.modules.jobs.state import JobActorKind, Transition, edge_for
from app.modules.safety.router import ReportCreate
from pydantic import ValidationError

pytestmark = pytest.mark.unit


def test_prompt18_role_permission_matrix() -> None:
    for perm in (JOBS_READ, USERS_READ, DASHBOARD_READ, RISK_READ, DATA_REQUESTS_READ):
        require("support", perm)
        require("moderator", perm)
        require("super_admin", perm)

    for perm in (JOBS_FORCE_CLOSE, USERS_MODERATE, RISK_MANAGE):
        with pytest.raises(Forbidden):
            require("support", perm)
        require("moderator", perm)
        require("super_admin", perm)

    with pytest.raises(Forbidden):
        require("support", DATA_REQUESTS_MANAGE)
    with pytest.raises(Forbidden):
        require("moderator", DATA_REQUESTS_MANAGE)
    require("super_admin", DATA_REQUESTS_MANAGE)

    with pytest.raises(Forbidden):
        require("unknown_role", DASHBOARD_READ)
    with pytest.raises(Forbidden):
        require("super_admin", "nonexistent.permission")
    assert set(ROLE_PERMISSIONS.keys()) == {"support", "moderator", "super_admin"}

    # D-18-G: deletion and the audit viewer/CSV are super_admin-only (G8).
    for perm in (USERS_DELETE, AUDIT_READ):
        with pytest.raises(Forbidden):
            require("support", perm)
        with pytest.raises(Forbidden):
            require("moderator", perm)
        require("super_admin", perm)


def test_admin_force_close_edges_are_admin_only() -> None:
    for from_status in (
        "OPEN",
        "REQUEST_PENDING",
        "ACCEPTED_AWAITING_FUNDING",
        "BOOKED",
        "IN_PROGRESS",
    ):
        edge = edge_for(Transition.ADMIN_FORCE_CLOSE, from_status)
        assert edge.actors == frozenset({JobActorKind.ADMIN})
        assert edge.to_status == "CANCELLED"
        assert edge.owner_prompt == "18"
    # The employer/worker cancel edges never gained the admin actor (D-18-B).
    cancel = edge_for(Transition.CANCEL, "BOOKED")
    assert JobActorKind.ADMIN not in cancel.actors


def test_report_create_rejects_both_job_and_assignment() -> None:
    with pytest.raises(ValidationError):
        ReportCreate(
            subject_user_id=uuid.uuid4(),
            category="harassment",
            job_id=uuid.uuid4(),
            assignment_id=uuid.uuid4(),
        )

    valid = ReportCreate(
        subject_user_id=uuid.uuid4(),
        category="harassment",
        job_id=uuid.uuid4(),
    )
    assert valid.assignment_id is None
