"""Scheduler contracts unit tests (Prompt 09 sections 8, 14, 28).

Fast, database-free: retry timing (no jitter, exactly 30/120/600/3600/3600),
failure classification, payload validation, manifest/registry consistency, and
the durable identity key helpers.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from app.modules.scheduler import recurrence
from app.modules.scheduler.contracts import (
    RETRY_DELAYS_SECONDS,
    SelfManagedContext,
    StaleClaimError,
    TerminalFailureError,
    UnknownActionTypeError,
    failure_class_for,
    retry_delay_seconds,
)
from app.modules.scheduler.handlers import production_registry
from app.modules.scheduler.manifest import (
    BY_TYPE,
    IMPLEMENTED,
    MANIFEST,
    RECURRING,
    ApprovalSlaPayload,
)
from pydantic import ValidationError

APPROVAL_SLA_TYPES = frozenset({"APPROVAL_QUEUE_SLA_20H", "APPROVAL_QUEUE_SLA_24H"})
DAILY_MAINTENANCE_TYPES = frozenset({"OTP_LOG_PURGE", "RETENTION_JOBS"})
HONOUR_VERIFY_ACTION_TYPE = "HONOUR_VERIFY"
TRUNCATE_RECONCILE_ACTION_TYPES = frozenset({"RECONCILE", "DISPUTE_OVERDUE_DIGEST", "LEDGER_CLOSE"})

pytestmark = pytest.mark.unit


def test_retry_delays_are_exact_no_jitter() -> None:
    """E11: first five retries are exactly 30s, 120s, 600s, 1h, 1h - never randomised."""
    assert RETRY_DELAYS_SECONDS == (30, 120, 600, 3600, 3600)
    assert [retry_delay_seconds(i) for i in range(1, 6)] == [30, 120, 600, 3600, 3600]


def test_failure_classes_are_distinct_and_complete() -> None:
    from app.modules.scheduler.contracts import FailureClass

    assert {member.value for member in FailureClass} == {
        "retryable_infra",
        "invalid_payload",
        "unsupported_handler",
        "obsolete",
        "definitive_rejection",
        "uncertain_external",
        "exhausted",
    }


def test_failure_classification_maps_exceptions() -> None:
    from app.modules.scheduler.contracts import FailureClass

    assert failure_class_for(RuntimeError("db down")) is FailureClass.RETRYABLE_INFRA
    assert failure_class_for(ValueError("bad payload")) is FailureClass.INVALID_PAYLOAD
    assert failure_class_for(UnknownActionTypeError("nope")) is FailureClass.UNSUPPORTED_HANDLER
    assert (
        failure_class_for(TerminalFailureError(FailureClass.DEFINITIVE_REJECTION, "rejected"))
        is FailureClass.DEFINITIVE_REJECTION
    )
    assert failure_class_for(StaleClaimError("lease lost")) is FailureClass.RETRYABLE_INFRA
    assert failure_class_for(KeyError("x")) is FailureClass.INVALID_PAYLOAD


def test_approval_sla_payload_requires_submission_identity() -> None:
    from app.modules.scheduler.manifest import ApprovalSlaPayload

    parsed = ApprovalSlaPayload.model_validate({"submitted_at": "2026-01-01T00:00:00+00:00"})
    assert parsed.submitted_at == "2026-01-01T00:00:00+00:00"
    with pytest.raises(ValueError):
        ApprovalSlaPayload.model_validate({})
    with pytest.raises(ValueError):
        ApprovalSlaPayload.model_validate({"submitted_at": 5})


def test_manifest_covers_all_section_28_types_and_implemented_matches_registry() -> None:
    """Section 28: the manifest governs all 37 listed types plus the 3 truncates."""
    section_28_types = {
        "HONOUR_VERIFY",
        "OTP_LOG_PURGE",
        "RETENTION_JOBS",
        "LEDGER_VERIFY",
        "RECONCILE",
        "PROVIDER_RECONCILE",
        "MATCH_AUTOEXPIRE",
        "INTEREST_PAYOUT",
        "SESSION_REMINDER",
        "DAILY_SUMMARY",
        "PAYMENT_ESCALATION",
        "DISPUTE_DUE_REMINDER",
        "DISPUTE_SLA_24H",
        "DISPUTE_SLA_48H",
        "DISPUTE_OVERDUE_DIGEST",
        "JOB_EXPIRE",
        "REVIEW_EXPIRE",
        "REQUEST_EXPIRE",
        "BOOKING_EXPIRE",
        "FUNDING_DEADLINE",
        "SCHEDULE_RELEASE",
        "JOB_STATUS_REMINDER",
        "WORKER_RESPONSE_SLA",
        "CLAIM_REVIEW_SLA",
        "RECONCILIATION_MISMATCH",
        "STUCK_PAYMENT",
        "INTEREST_RECONCILE",
        "LEDGER_CLOSE",
        "REFUND_SLA",
        "WORKER_REVIEW_SLA",
        "EMPLOYER_REVIEW_SLA",
        "APPROVAL_QUEUE_SLA_20H",
        "APPROVAL_QUEUE_SLA_24H",
    }
    manifest_types = set(BY_TYPE)
    assert section_28_types <= manifest_types
    assert {
        "RECONCILE",
        "DISPUTE_OVERDUE_DIGEST",
        "LEDGER_CLOSE",
    } == TRUNCATE_RECONCILE_ACTION_TYPES
    # The manifest is a superset: §28 canonical names are mandatory coverage;
    # Part M8 narrative timer names remain declared alongside them.
    assert manifest_types >= section_28_types | TRUNCATE_RECONCILE_ACTION_TYPES
    assert len(MANIFEST) >= 37

    registry_types = set(production_registry().action_types())
    assert registry_types == IMPLEMENTED
    assert HONOUR_VERIFY_ACTION_TYPE in registry_types
    assert registry_types >= APPROVAL_SLA_TYPES
    assert {"OTP_LOG_PURGE", "RETENTION_JOBS"} == DAILY_MAINTENANCE_TYPES
    for action_type in registry_types:
        assert BY_TYPE[action_type].readiness == "implemented"
    # Modes: only HONOUR_VERIFY and LEDGER_VERIFY are replay-safe self-managed.
    from app.modules.scheduler.contracts import HandlerMode

    registry = production_registry()
    modes = {action_type: registry.get(action_type).mode for action_type in registry_types}  # type: ignore[union-attr]
    assert modes["HONOUR_VERIFY"] is HandlerMode.SELF_MANAGED
    assert modes["LEDGER_VERIFY"] is HandlerMode.SELF_MANAGED
    for action_type in APPROVAL_SLA_TYPES | DAILY_MAINTENANCE_TYPES:
        assert modes[action_type] is HandlerMode.TRANSACTIONAL


def test_every_recurring_type_has_a_recurring_spec() -> None:
    assert {spec.action_type for spec in RECURRING} == {
        "HONOUR_VERIFY",
        "LEDGER_VERIFY",
        "OTP_LOG_PURGE",
        "RETENTION_JOBS",
        "RECONCILE",
        "DISPUTE_OVERDUE_DIGEST",
    }


def test_occurrence_identity_is_stable_per_type_and_ist_business_date() -> None:
    from app.modules.scheduler.service import occurrence_logical_key

    key = occurrence_logical_key("OTP_LOG_PURGE", dt.date(2026, 12, 10), generation=1)
    assert key == "OTP_LOG_PURGE:daily:2026-12-10:v1"
    entity = recurrence.occurrence_entity_id("OTP_LOG_PURGE", dt.date(2026, 12, 10))
    assert entity == uuid.uuid5(
        uuid.NAMESPACE_URL,
        "https://mokama.invalid/scheduler/occurrence/OTP_LOG_PURGE/2026-12-10",
    )
    assert entity == recurrence.occurrence_entity_id("OTP_LOG_PURGE", dt.date(2026, 12, 10))
    assert entity != recurrence.occurrence_entity_id("RETENTION_JOBS", dt.date(2026, 12, 10))


def test_self_managed_context_state_helpers() -> None:
    from app.modules.scheduler.contracts import Claim

    claim = Claim(
        action_id=uuid.uuid4(),
        action_type="LEDGER_VERIFY",
        entity_type="ledger_verification",
        entity_id=uuid.uuid4(),
        logical_key="LEDGER_VERIFY:daily:2026-12-10:v1",
        payload={"scheduled_for": "2026-12-10T03:00:00+05:30"},
        lease_token=uuid.uuid4(),
        fencing_token=1,
        attempts=1,
        original_run_at=dt.datetime(2026, 12, 10, 3, 0, tzinfo=dt.UTC),
        state={"done_operations": {"finding:abc": {"kind": "unbalanced_group"}}},
    )

    async def _renew() -> bool:
        return True

    ctx = SelfManagedContext(claim=claim, clock=object(), sessions=None, renew=_renew)  # type: ignore[arg-type]
    assert ctx.is_done("finding:abc") is True
    assert ctx.is_done("finding:zzz") is False
    ctx.mark_done("finding:zzz", kind="stuck_tranche")
    assert ctx.state["done_operations"]["finding:zzz"] == {"kind": "stuck_tranche"}
    # Replay with the same persisted state map resumes where the run left off.
    ctx2 = SelfManagedContext(claim=claim, clock=object(), sessions=None, renew=_renew)  # type: ignore[arg-type]
    assert ctx2.is_done("finding:abc") and ctx2.is_done("finding:zzz")


def test_ledger_verify_reasons_are_fixed() -> None:
    from app.modules.scheduler.handlers import LEDGER_FINDING_KINDS

    assert LEDGER_FINDING_KINDS == (
        "unbalanced_group",
        "tranche_total_mismatch",
        "stuck_tranche",
        "hold_expiring",
    )


def test_scheduled_action_payload_validation() -> None:
    model = BY_TYPE["APPROVAL_QUEUE_SLA_20H"].payload_model
    model.model_validate({"submitted_at": "2026-01-01T00:00:00+00:00"})
    with pytest.raises(ValidationError):
        model.model_validate({})
    assert ApprovalSlaPayload.model_validate(
        {"submitted_at": "2026-01-01T00:00:00+00:00"}
    ).submitted_at
