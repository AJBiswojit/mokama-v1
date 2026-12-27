"""Prompt 15 pure policy tests: windows, the frozen cutoff, distance, edges."""

from __future__ import annotations

import datetime as dt

import pytest
from app.db.models.enums import WorkStatus
from app.modules.honour import events as honour_policy
from app.modules.jobs.state import Transition, edge_for
from app.modules.requests.state import (
    AssignmentTransition,
    assignment_transition_for,
    refuse_future_assignment,
)
from app.modules.work import state as work_state

pytestmark = pytest.mark.unit

START = dt.datetime(2026, 12, 20, 9, 0, tzinfo=dt.UTC)
END = dt.datetime(2026, 12, 20, 17, 0, tzinfo=dt.UTC)


def test_no_show_cutoff_is_min_start_plus_4h_end() -> None:
    assert work_state.no_show_cutoff(START, END) == START + dt.timedelta(hours=4)
    short_end = START + dt.timedelta(hours=2)
    assert work_state.no_show_cutoff(START, short_end) == short_end
    exact_end = START + dt.timedelta(hours=4)
    assert work_state.no_show_cutoff(START, exact_end) == exact_end


def test_cutoff_is_the_single_shared_honour_calculation() -> None:
    assert work_state.no_show_cutoff is honour_policy.no_show_cutoff
    assert dt.timedelta(hours=4) == honour_policy.NO_SHOW_CUTOFF
    from app.modules.honour.service import NO_SHOW_CUTOFF

    assert NO_SHOW_CUTOFF == honour_policy.NO_SHOW_CUTOFF


def test_arrival_and_finish_windows_open_60_minutes_early() -> None:
    assert work_state.arrival_window_opens_at(START) == START - dt.timedelta(minutes=60)
    assert work_state.finish_window_opens_at(END) == END - dt.timedelta(minutes=60)


def test_due_uses_signed_adjustment() -> None:
    assert work_state.due_paise(agreed_wage_paise=60000, wage_adjustment_paise=0) == 60000
    assert work_state.due_paise(agreed_wage_paise=60000, wage_adjustment_paise=-15000) == 45000
    assert work_state.due_paise(agreed_wage_paise=60000, wage_adjustment_paise=5000) == 65000


def test_terminal_states_for_completion_derivation() -> None:
    assert frozenset({"PAID", "ABSENT", "NO_SHOW", "CANCELLED"}) == work_state.TERMINAL_DAY_STATES
    assert not work_state.is_terminal("DISPUTED")
    assert not work_state.is_terminal("WORK_FINISHED")
    assert work_state.is_terminal("PAID")


def test_e4_status_set_is_complete() -> None:
    assert {member.value for member in WorkStatus} == {
        "SCHEDULED",
        "UNFUNDED",
        "WORKER_ARRIVED",
        "ARRIVAL_CONFIRMED",
        "WORK_FINISHED",
        "APPROVED",
        "AUTO_APPROVED",
        "ABSENT",
        "NO_SHOW",
        "CANCELLED",
        "DISPUTED",
        "PAID",
    }


def test_haversine_rounds_to_whole_metres() -> None:
    assert work_state.haversine_distance_m(20.0, 85.0, 20.0, 85.0) == 0
    # 0.001 degrees of latitude is about 111 metres.
    assert 110 <= work_state.haversine_distance_m(20.0, 85.0, 20.001, 85.0) <= 112
    # Antipodal points are half the Earth's circumference apart.
    distance = work_state.haversine_distance_m(0.0, 0.0, 0.0, 180.0)
    assert abs(distance - 20_015_087) < 1000


def test_prompt_15_job_edges_are_executable() -> None:
    assert edge_for(Transition.WORK_START, "BOOKED").to_status == "IN_PROGRESS"
    assert edge_for(Transition.WORK_COMPLETE, "BOOKED").to_status == "COMPLETED"
    assert edge_for(Transition.WORK_COMPLETE, "IN_PROGRESS").to_status == "COMPLETED"
    assert edge_for(Transition.REOPEN, "BOOKED").to_status == "OPEN"
    assert edge_for(Transition.REOPEN, "IN_PROGRESS").to_status == "OPEN"


def test_prompt_15_assignment_edges_are_executable() -> None:
    assert assignment_transition_for("booked", "in_progress") is AssignmentTransition.START_WORK
    assert assignment_transition_for("booked", "completed") is AssignmentTransition.COMPLETE
    assert assignment_transition_for("in_progress", "completed") is AssignmentTransition.COMPLETE
    # Assignment cancellation stays owned by the cancellation flows (14/15),
    # not by the work-execution completion cascade.
    error = refuse_future_assignment("booked", "cancelled")
    assert error.details.get("owner_prompt") == "14/15"
