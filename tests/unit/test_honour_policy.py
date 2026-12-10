"""Prompt 08 unit coverage: honour policy catalogue and durable identity.

Pure policy arithmetic and typing lives here; anything touching PostgreSQL
persistence, locks or HTTP lives in the integration suite.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid

import pytest
from app.db.models.enums import HonourEventType
from app.modules.honour.events import (
    COUNTER_EFFECTS,
    COUNTER_NAMES,
    EVENT_ROLES,
    EVENT_SCOPES,
    FAIRNESS_ZERO_TYPES,
    FAST_ACCEPT_WINDOW,
    KEY_PATTERN,
    LABEL_THRESHOLDS,
    MAX_KEY_LENGTH,
    NON_APPEALABLE_TYPES,
    OPERATION_REF_PATTERN,
    SCORE_MAX,
    SCORE_MIN,
    SCORE_START,
    WEIGHT_SETTINGS,
    AdminAdjustEvidence,
    CorrectionEvidence,
    DisputeOutcomeEvidence,
    FastAcceptEvidence,
    NoShowEvidence,
    RequestEvidence,
    build_event_key,
    clamp,
    label_for,
    local_day_bounds,
    parse_evidence,
)
from app.modules.reference.settings_registry import REGISTRY

pytestmark = pytest.mark.unit


class TestScorePolicy:
    def test_score_start_and_bounds_are_frozen_policy(self) -> None:
        assert (SCORE_START, SCORE_MIN, SCORE_MAX) == (50, 0, 100)

    def test_clamp_bounds_every_delta(self) -> None:
        assert clamp(98 + 5) == 100
        assert clamp(-3 - 8) == 0
        assert clamp(50) == 50

    @pytest.mark.parametrize(
        ("score", "label"),
        [
            (100, "Excellent"),
            (85, "Excellent"),
            (84, "Good"),
            (70, "Good"),
            (69, "Average"),
            (50, "Average"),
            (49, "Below Average"),
            (30, "Below Average"),
            (29, "Poor"),
            (0, "Poor"),
        ],
    )
    def test_label_thresholds_and_exact_names(self, score: int, label: str) -> None:
        assert label_for(score) == label

    def test_label_threshold_table_is_binding(self) -> None:
        assert LABEL_THRESHOLDS == (
            (85, "Excellent"),
            (70, "Good"),
            (50, "Average"),
            (30, "Below Average"),
            (0, "Poor"),
        )


class TestWeightRegistry:
    def test_every_event_type_resolves_a_weight_source(self) -> None:
        assert set(WEIGHT_SETTINGS) == set(HonourEventType)

    def test_approved_settings_keys_exist_with_binding_defaults(self) -> None:
        by_key = {definition.key: definition for definition in REGISTRY}
        expected = {
            "HONOUR_COMPLETED_WORK_DELTA": 5,
            "HONOUR_FAST_ACCEPT_DELTA": 2,
            "HONOUR_NO_RESPONSE_DELTA": 0,
            "HONOUR_REJECTED_REQUEST_DELTA": 0,
            "HONOUR_NO_SHOW_DELTA": -8,
            "HONOUR_WORKER_CANCEL_DELTA": -6,
            "HONOUR_EMPLOYER_ON_TIME_DELTA": 3,
            "HONOUR_FUNDING_MISSED_DELTA": -2,
            "HONOUR_EMPLOYER_LATE_CANCEL_DELTA": -3,
            "HONOUR_EMPLOYER_SILENT_REVIEW_DELTA": -1,
            "HONOUR_DISPUTE_RAISED_DELTA": 0,
            "HONOUR_DISPUTE_LOST_DELTA": -5,
            "HONOUR_DISPUTE_WON_DELTA": 2,
            "HONOUR_DISPUTE_NEUTRAL_DELTA": 0,
            "HONOUR_DISPUTE_FRIVOLOUS_DELTA": -3,
            "HONOUR_ADMIN_ADJUST_MAX": 10,
        }
        for key, default in expected.items():
            assert by_key[key].default == default, key

    def test_zero_weight_fairness_keys_are_locked_at_zero(self) -> None:
        by_key = {definition.key: definition for definition in REGISTRY}
        for key in (
            "HONOUR_NO_RESPONSE_DELTA",
            "HONOUR_REJECTED_REQUEST_DELTA",
            "HONOUR_DISPUTE_RAISED_DELTA",
            "HONOUR_DISPUTE_NEUTRAL_DELTA",
        ):
            definition = by_key[key]
            assert (definition.minimum, definition.maximum) == (0, 0), key
            assert definition.default == 0, key

    def test_admin_adjust_cap_cannot_exceed_binding_ten(self) -> None:
        by_key = {definition.key: definition for definition in REGISTRY}
        definition = by_key["HONOUR_ADMIN_ADJUST_MAX"]
        assert (definition.minimum, definition.maximum) == (1, 10)
        assert WEIGHT_SETTINGS[HonourEventType.ADMIN_ADJUST] is None
        assert WEIGHT_SETTINGS[HonourEventType.CORRECTION] is None

    def test_fairness_zero_types_are_the_binding_four(self) -> None:
        assert (
            frozenset(
                {
                    HonourEventType.NO_RESPONSE,
                    HonourEventType.REJECTED_REQUEST,
                    HonourEventType.DISPUTE_RAISED,
                    HonourEventType.DISPUTE_NEUTRAL,
                }
            )
            == FAIRNESS_ZERO_TYPES
        )

    def test_non_appealable_types_carry_no_consequential_finding(self) -> None:
        assert (
            frozenset(
                {
                    HonourEventType.NO_RESPONSE,
                    HonourEventType.REJECTED_REQUEST,
                    HonourEventType.DISPUTE_RAISED,
                }
            )
            == NON_APPEALABLE_TYPES
        )


class TestRoleScopeCounterMaps:
    def test_event_roles_match_binding_matrix(self) -> None:
        assert EVENT_ROLES[HonourEventType.FAST_ACCEPT] == frozenset({"worker"})
        assert EVENT_ROLES[HonourEventType.EMPLOYER_ON_TIME] == frozenset({"employer"})
        assert EVENT_ROLES[HonourEventType.CORRECTION] == frozenset({"worker", "employer"})

    def test_scopes_are_durable_and_per_event(self) -> None:
        assert EVENT_SCOPES[HonourEventType.COMPLETED_WORK] == frozenset({"assignment"})
        assert EVENT_SCOPES[HonourEventType.FUNDING_MISSED] == frozenset({"funding_obligation"})
        assert EVENT_SCOPES[HonourEventType.ADMIN_ADJUST] == frozenset({"admin_operation"})
        assert EVENT_SCOPES[HonourEventType.CORRECTION] == frozenset({"honour_event"})
        assert EVENT_SCOPES[HonourEventType.WORKER_NO_SHOW] == frozenset(
            {"work_day", "hourly_session"}
        )

    def test_counters_map_binding_business_meanings_only(self) -> None:
        assert COUNTER_EFFECTS[(HonourEventType.COMPLETED_WORK, "worker")] == ("jobs_completed")
        assert COUNTER_EFFECTS[(HonourEventType.COMPLETED_WORK, "employer")] == ("jobs_completed")
        assert COUNTER_EFFECTS[(HonourEventType.WORKER_NO_SHOW, "worker")] == "no_shows"
        assert COUNTER_EFFECTS[(HonourEventType.NO_RESPONSE, "worker")] == "no_responses"
        assert COUNTER_EFFECTS[(HonourEventType.FUNDING_MISSED, "employer")] == ("late_fundings")
        assert (
            frozenset({"jobs_completed", "no_shows", "no_responses", "late_fundings"})
            == COUNTER_NAMES
        )
        # Admin adjustments and non-binding events never touch counters.
        assert (HonourEventType.ADMIN_ADJUST, "worker") not in COUNTER_EFFECTS
        assert (HonourEventType.ADMIN_ADJUST, "employer") not in COUNTER_EFFECTS
        assert (HonourEventType.EMPLOYER_ON_TIME, "employer") not in COUNTER_EFFECTS
        assert (HonourEventType.WORKER_CANCEL, "worker") not in COUNTER_EFFECTS
        assert (HonourEventType.DISPUTE_LOST, "worker") not in COUNTER_EFFECTS


class TestDurableIdentity:
    def test_key_follows_part_d7_shape(self) -> None:
        event_id = uuid.uuid4()
        user_id = uuid.uuid4()
        key = build_event_key(
            event_type=HonourEventType.COMPLETED_WORK,
            scope_type="assignment",
            scope_id=str(event_id),
            user_id=user_id,
            role="worker",
        )
        assert key == f"completed_work:assignment:{event_id}:{user_id}:worker"
        assert len(key) <= MAX_KEY_LENGTH
        assert (
            KEY_PATTERN.format(
                event_type="completed_work",
                scope_type="assignment",
                scope_id=event_id,
                user_id=user_id,
                role="worker",
            )
            == key
        )

    def test_distinct_scope_events_do_not_collide(self) -> None:
        user = uuid.uuid4()
        one = build_event_key(
            event_type=HonourEventType.FAST_ACCEPT,
            scope_type="assignment",
            scope_id=str(uuid.uuid4()),
            user_id=user,
            role="worker",
        )
        two = build_event_key(
            event_type=HonourEventType.FAST_ACCEPT,
            scope_type="assignment",
            scope_id=str(uuid.uuid4()),
            user_id=user,
            role="worker",
        )
        assert one != two

    def test_same_identity_replays_identically(self) -> None:
        arguments: tuple[object, ...] = (
            HonourEventType.WORKER_NO_SHOW,
            "work_day",
            str(uuid.uuid4()),
            uuid.uuid4(),
            "worker",
        )
        first = build_event_key(*arguments)  # type: ignore[arg-type]
        second = build_event_key(*arguments)  # type: ignore[arg-type]
        assert first == second

    def test_role_and_event_type_partition_identities(self) -> None:
        scope = str(uuid.uuid4())
        user = uuid.uuid4()
        worker = build_event_key(
            event_type=HonourEventType.COMPLETED_WORK,
            scope_type="assignment",
            scope_id=scope,
            user_id=user,
            role="worker",
        )
        employer = build_event_key(
            event_type=HonourEventType.COMPLETED_WORK,
            scope_type="assignment",
            scope_id=scope,
            user_id=user,
            role="employer",
        )
        other = build_event_key(
            event_type=HonourEventType.WORKER_CANCEL,
            scope_type="assignment",
            scope_id=scope,
            user_id=user,
            role="worker",
        )
        assert len({worker, employer, other}) == 3

    def test_identity_rejects_random_or_unbounded_parts(self) -> None:
        with pytest.raises(ValueError):
            build_event_key(
                event_type=HonourEventType.COMPLETED_WORK,
                scope_type="assignment",
                scope_id="a:b",
                user_id=uuid.uuid4(),
                role="worker",
            )
        with pytest.raises(ValueError):
            build_event_key(
                event_type=HonourEventType.COMPLETED_WORK,
                scope_type="assignment",
                scope_id="",
                user_id=uuid.uuid4(),
                role="worker",
            )

    def test_operation_ref_pattern_is_bounded(self) -> None:
        pattern = re.compile(OPERATION_REF_PATTERN)
        assert pattern.fullmatch("op_12345678")
        assert not pattern.fullmatch("short")
        assert not pattern.fullmatch("has spaces here")
        assert not pattern.fullmatch("x" * 65)


class TestEvidenceContracts:
    def test_fast_accept_evidence_is_typed(self) -> None:
        evidence = parse_evidence(
            HonourEventType.FAST_ACCEPT,
            {
                "assignment_id": str(uuid.uuid4()),
                "request_id": str(uuid.uuid4()),
                "booking_confirmed": True,
                "payment_mode": "ESCROW",
            },
        )
        assert isinstance(evidence, FastAcceptEvidence)

    def test_fast_accept_evidence_rejects_missing_fields(self) -> None:
        with pytest.raises(ValueError):
            parse_evidence(HonourEventType.FAST_ACCEPT, {"assignment_id": str(uuid.uuid4())})

    def test_no_show_requires_work_unit_reference_and_flags(self) -> None:
        ok = parse_evidence(
            HonourEventType.WORKER_NO_SHOW,
            {
                "work_day_id": str(uuid.uuid4()),
                "no_fault_exception": False,
                "arrival_recorded": False,
            },
        )
        assert isinstance(ok, NoShowEvidence)
        with pytest.raises(ValueError):
            parse_evidence(
                HonourEventType.WORKER_NO_SHOW,
                {"work_day_id": str(uuid.uuid4())},
            )

    def test_request_evidence_requires_request_reference(self) -> None:
        evidence = parse_evidence(HonourEventType.NO_RESPONSE, {"request_id": str(uuid.uuid4())})
        assert isinstance(evidence, RequestEvidence)

    def test_dispute_outcome_evidence_is_typed(self) -> None:
        evidence = parse_evidence(
            HonourEventType.DISPUTE_LOST,
            {
                "dispute_id": str(uuid.uuid4()),
                "fault_attributed_to": str(uuid.uuid4()),
            },
        )
        assert isinstance(evidence, DisputeOutcomeEvidence)

    def test_correction_requires_reversal_identity(self) -> None:
        evidence = parse_evidence(
            HonourEventType.CORRECTION,
            {
                "reverses_event_id": str(uuid.uuid4()),
                "appeal_id": str(uuid.uuid4()),
            },
        )
        assert isinstance(evidence, CorrectionEvidence)
        with pytest.raises(ValueError):
            parse_evidence(HonourEventType.CORRECTION, {"appeal_id": str(uuid.uuid4())})

    def test_admin_adjust_evidence_accepts_operation_ref(self) -> None:
        evidence = parse_evidence(HonourEventType.ADMIN_ADJUST, {"operation_ref": "op_12345678"})
        assert isinstance(evidence, AdminAdjustEvidence)

    def test_unknown_or_missing_evidence_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            parse_evidence(HonourEventType.COMPLETED_WORK, {"note": "anything"})


class TestTimeBoundaries:
    def test_fast_accept_window_is_five_minutes(self) -> None:
        assert dt.timedelta(minutes=5) == FAST_ACCEPT_WINDOW

    def test_local_day_bounds_are_ist(self) -> None:
        now = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.UTC)
        start, end = local_day_bounds(now)
        assert (end - start) == dt.timedelta(days=1)
        # 2026-12-10 12:00 UTC is 17:30 IST; the IST day began 2026-12-09 18:30 UTC.
        assert start == dt.datetime(2026, 12, 9, 18, 30, tzinfo=dt.UTC)
