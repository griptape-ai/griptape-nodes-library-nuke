from __future__ import annotations

import pytest

from nuke_host_api import run_outcome
from nuke_host_api.protocol import ExecutionState
from nuke_host_api.run_outcome import RunOutcome


@pytest.fixture
def outcome() -> RunOutcome:
    return RunOutcome()


def test_a_start_failure_outranks_a_cancel_and_a_node_error(outcome: RunOutcome) -> None:
    run_outcome.begin_host_run(outcome, frozenset())
    run_outcome.note_node_error(outcome, "node broke")
    run_outcome.on_cancelled(outcome, "stopped", "wf1")

    verdict = run_outcome.conclude(outcome, "start refused", "wf1")

    assert (verdict.state, verdict.detail) == (ExecutionState.FAILED, "start refused")


def test_a_cancel_outranks_a_node_error(outcome: RunOutcome) -> None:
    run_outcome.note_node_error(outcome, "node broke")

    verdict = run_outcome.on_cancelled(outcome, "stopped", "wf1")

    assert verdict is not None
    assert verdict.state == ExecutionState.CANCELLED


def test_the_first_node_error_is_the_reason(outcome: RunOutcome) -> None:
    run_outcome.note_node_error(outcome, "first")
    run_outcome.note_node_error(outcome, "second")

    assert run_outcome.conclude(outcome, None, "wf1").detail == "first"


def test_an_editor_run_concludes_on_resolve_at_its_terminal_node(outcome: RunOutcome) -> None:
    verdict = run_outcome.on_resolved(outcome, "End Flow", "wf1")

    assert verdict is not None
    assert (verdict.state, verdict.terminal_node) == (ExecutionState.SUCCEEDED, "End Flow")


def test_a_host_run_does_not_conclude_on_engine_events(outcome: RunOutcome) -> None:
    run_outcome.begin_host_run(outcome, frozenset())

    assert run_outcome.on_resolved(outcome, "End Flow", "wf1") is None
    assert run_outcome.on_cancelled(outcome, "stopped", "wf1") is None
    assert run_outcome.conclude(outcome, None, "wf1").state == ExecutionState.CANCELLED


def test_concluding_forgets_the_run_but_remembers_the_verdict(outcome: RunOutcome) -> None:
    run_outcome.begin_host_run(outcome, frozenset())
    run_outcome.note_node_error(outcome, "node broke")
    verdict = run_outcome.conclude(outcome, None, "wf1")

    assert run_outcome.host_run(outcome) is False
    assert run_outcome.last(outcome) == verdict
    assert run_outcome.conclude(outcome, None, "wf1").state == ExecutionState.SUCCEEDED


def test_a_workflow_with_no_finished_run_has_no_verdict(outcome: RunOutcome) -> None:
    """A reload makes a new outcome, so the previous graph's verdict is never reported for the new one."""
    run_outcome.begin_host_run(outcome, frozenset())

    assert run_outcome.last(outcome) is None


def test_a_host_run_that_resolves_no_end_node_fails_naming_where_it_stopped(outcome: RunOutcome) -> None:
    run_outcome.begin_host_run(outcome, frozenset({"End Flow"}))
    run_outcome.note_node_resolved(outcome, "Subflow")
    run_outcome.on_resolved(outcome, "Subflow", "wf1")

    verdict = run_outcome.conclude(outcome, None, "wf1")

    assert verdict.state == ExecutionState.FAILED
    assert verdict.detail == "The run stopped at 'Subflow' before 'End Flow' ran, so the workflow produced no outputs."


def test_a_host_run_succeeds_once_any_end_node_resolves(outcome: RunOutcome) -> None:
    run_outcome.begin_host_run(outcome, frozenset({"End A", "End B"}))
    run_outcome.note_node_resolved(outcome, "End B")

    assert run_outcome.conclude(outcome, None, "wf1").state == ExecutionState.SUCCEEDED


def test_a_node_error_outranks_a_missing_end_node(outcome: RunOutcome) -> None:
    run_outcome.begin_host_run(outcome, frozenset({"End Flow"}))
    run_outcome.note_node_error(outcome, "node broke")

    assert run_outcome.conclude(outcome, None, "wf1").detail == "node broke"


def test_an_end_node_resolved_before_the_run_does_not_count(outcome: RunOutcome) -> None:
    run_outcome.note_node_resolved(outcome, "End Flow")
    run_outcome.begin_host_run(outcome, frozenset({"End Flow"}))

    assert run_outcome.conclude(outcome, None, "wf1").state == ExecutionState.FAILED


def test_a_host_run_with_no_declared_end_node_is_not_held_to_one(outcome: RunOutcome) -> None:
    run_outcome.begin_host_run(outcome, frozenset())

    assert run_outcome.conclude(outcome, None, "wf1").state == ExecutionState.SUCCEEDED


def test_two_loaded_workflows_track_independent_verdicts() -> None:
    """A node error in one workflow's run must not bleed into another's verdict."""
    first, second = RunOutcome(), RunOutcome()
    run_outcome.begin_host_run(first, frozenset({"End Flow"}))
    run_outcome.begin_host_run(second, frozenset({"End Flow"}))
    run_outcome.note_node_error(first, "wf1 broke")
    run_outcome.note_node_resolved(second, "End Flow")

    verdict1 = run_outcome.conclude(first, None, "wf1")
    verdict2 = run_outcome.conclude(second, None, "wf2")

    assert (verdict1.state, verdict1.detail, verdict1.workflow_id) == (ExecutionState.FAILED, "wf1 broke", "wf1")
    assert (verdict2.state, verdict2.workflow_id) == (ExecutionState.SUCCEEDED, "wf2")
    assert run_outcome.last(first) == verdict1
    assert run_outcome.last(second) == verdict2
