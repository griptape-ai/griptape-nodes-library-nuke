"""Derive run verdicts from engine terminal events."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from nuke_host_api.events import NukeExecutionStateEvent
from nuke_host_api.protocol import ExecutionState

# Bridge callbacks run on engine worker threads; the host run concludes on the loop.
_LOCK = threading.Lock()


@dataclass
class RunOutcome:
    """One loaded workflow's run in progress and its last verdict."""

    host_run: bool = False
    node_error: str = ""
    cancel_detail: str | None = None
    terminal_node: str = ""
    # Reaching End Flow is what a host run promises; the engine reports success for a run whose
    # control chain just stops (griptape-nodes-engine#6210).
    end_nodes: frozenset[str] = frozenset()
    reached_end: bool = False
    last: NukeExecutionStateEvent | None = None


def begin_host_run(outcome: RunOutcome, end_nodes: frozenset[str]) -> None:
    """Hold the verdict until the start request answers, and fail it unless one of ``end_nodes`` resolves."""
    with _LOCK:
        _reset(outcome)
        outcome.host_run = True
        outcome.end_nodes = end_nodes


def host_run(outcome: RunOutcome) -> bool:
    with _LOCK:
        return outcome.host_run


def note_node_error(outcome: RunOutcome, message: str) -> None:
    with _LOCK:
        if not outcome.node_error:
            outcome.node_error = message or "A node failed."


def note_node_resolved(outcome: RunOutcome, node_name: str) -> None:
    with _LOCK:
        if node_name in outcome.end_nodes:
            outcome.reached_end = True


def on_resolved(outcome: RunOutcome, terminal_node: str, workflow_id: str) -> NukeExecutionStateEvent | None:
    with _LOCK:
        outcome.terminal_node = terminal_node
        return None if outcome.host_run else _conclude(outcome, None, workflow_id)


def on_cancelled(outcome: RunOutcome, detail: str, workflow_id: str) -> NukeExecutionStateEvent | None:
    with _LOCK:
        outcome.cancel_detail = detail
        return None if outcome.host_run else _conclude(outcome, None, workflow_id)


def conclude(outcome: RunOutcome, start_failure: str | None, workflow_id: str) -> NukeExecutionStateEvent:
    with _LOCK:
        return _conclude(outcome, start_failure, workflow_id)


def last(outcome: RunOutcome) -> NukeExecutionStateEvent | None:
    with _LOCK:
        return outcome.last


def _conclude(outcome: RunOutcome, start_failure: str | None, workflow_id: str) -> NukeExecutionStateEvent:
    if start_failure is not None:
        state, detail = ExecutionState.FAILED, start_failure
    elif outcome.cancel_detail is not None:
        state, detail = ExecutionState.CANCELLED, outcome.cancel_detail
    elif outcome.node_error:
        state, detail = ExecutionState.FAILED, outcome.node_error
    elif outcome.end_nodes and not outcome.reached_end:
        state, detail = ExecutionState.FAILED, _end_not_reached_detail(outcome)
    else:
        state, detail = ExecutionState.SUCCEEDED, "Workflow finished."
    verdict = NukeExecutionStateEvent(
        state=state, terminal_node=outcome.terminal_node, detail=detail, workflow_id=workflow_id
    )
    _reset(outcome)
    outcome.last = verdict
    return verdict


def _end_not_reached_detail(outcome: RunOutcome) -> str:
    end_nodes = " or ".join(f"'{name}'" for name in sorted(outcome.end_nodes))
    if outcome.terminal_node:
        stopped = f"The run stopped at '{outcome.terminal_node}'"
    else:
        stopped = "The run stopped"
    return f"{stopped} before {end_nodes} ran, so the workflow produced no outputs."


def _reset(outcome: RunOutcome) -> None:
    """Forget the run in progress; the last verdict stays until the next one replaces it."""
    outcome.host_run = False
    outcome.node_error = ""
    outcome.cancel_detail = None
    outcome.terminal_node = ""
    outcome.end_nodes = frozenset()
    outcome.reached_end = False
