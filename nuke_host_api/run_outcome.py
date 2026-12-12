"""Derive run verdicts from engine terminal events, one per loaded workflow's open_id."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from nuke_host_api.events import NukeExecutionStateEvent
from nuke_host_api.protocol import ExecutionState

# Bridge callbacks run on engine worker threads; a host run concludes on the loop.
_LOCK = threading.Lock()


@dataclass
class _RunState:
    host_run: bool = False
    node_error: str = ""
    cancel_detail: str | None = None
    terminal_node: str = ""
    # Reaching End Flow is what a host run promises; the engine reports success for a run whose
    # control chain just stops (griptape-nodes-engine#6210).
    end_nodes: frozenset[str] = field(default_factory=frozenset)
    reached_end: bool = False
    last: NukeExecutionStateEvent | None = None
    last_workflow_id: str = ""


_STATE: dict[str, _RunState] = {}


def _state(open_id: str) -> _RunState:
    state = _STATE.get(open_id)
    if state is None:
        state = _RunState()
        _STATE[open_id] = state
    return state


def begin_host_run(open_id: str, end_nodes: frozenset[str]) -> None:
    """Hold the verdict until the start request answers, and fail it unless one of ``end_nodes`` resolves."""
    with _LOCK:
        _reset(open_id)
        state = _state(open_id)
        state.host_run = True
        state.end_nodes = end_nodes


def host_run(open_id: str) -> bool:
    with _LOCK:
        return _state(open_id).host_run


def note_node_error(open_id: str, message: str) -> None:
    with _LOCK:
        state = _state(open_id)
        if not state.node_error:
            state.node_error = message or "A node failed."


def note_node_resolved(open_id: str, node_name: str) -> None:
    with _LOCK:
        state = _state(open_id)
        if node_name in state.end_nodes:
            state.reached_end = True


def on_resolved(open_id: str, terminal_node: str, workflow_id: str) -> NukeExecutionStateEvent | None:
    with _LOCK:
        state = _state(open_id)
        state.terminal_node = terminal_node
        return None if state.host_run else _conclude(open_id, None, workflow_id)


def on_cancelled(open_id: str, detail: str, workflow_id: str) -> NukeExecutionStateEvent | None:
    with _LOCK:
        state = _state(open_id)
        state.cancel_detail = detail
        return None if state.host_run else _conclude(open_id, None, workflow_id)


def conclude(open_id: str, start_failure: str | None, workflow_id: str) -> NukeExecutionStateEvent:
    with _LOCK:
        return _conclude(open_id, start_failure, workflow_id)


def last(open_id: str, workflow_id: str) -> NukeExecutionStateEvent | None:
    with _LOCK:
        state = _STATE.get(open_id)
        if state is None or state.last is None or state.last_workflow_id != workflow_id:
            return None
        return state.last


def clear(open_id: str) -> None:
    with _LOCK:
        _STATE.pop(open_id, None)


def clear_all() -> None:
    with _LOCK:
        _STATE.clear()


def _conclude(open_id: str, start_failure: str | None, workflow_id: str) -> NukeExecutionStateEvent:
    state = _state(open_id)
    if start_failure is not None:
        state_name, detail = ExecutionState.FAILED, start_failure
    elif state.cancel_detail is not None:
        state_name, detail = ExecutionState.CANCELLED, state.cancel_detail
    elif state.node_error:
        state_name, detail = ExecutionState.FAILED, state.node_error
    elif state.end_nodes and not state.reached_end:
        state_name, detail = ExecutionState.FAILED, _end_not_reached_detail(state)
    else:
        state_name, detail = ExecutionState.SUCCEEDED, "Workflow finished."
    verdict = NukeExecutionStateEvent(
        state=state_name, terminal_node=state.terminal_node, detail=detail, workflow_id=workflow_id
    )
    _reset(open_id)
    state = _state(open_id)
    state.last = verdict
    state.last_workflow_id = workflow_id
    return verdict


def _end_not_reached_detail(state: _RunState) -> str:
    end_nodes = " or ".join(f"'{name}'" for name in sorted(state.end_nodes))
    if state.terminal_node:
        stopped = f"The run stopped at '{state.terminal_node}'"
    else:
        stopped = "The run stopped"
    return f"{stopped} before {end_nodes} ran, so the workflow produced no outputs."


def _reset(open_id: str) -> None:
    """Clear everything but the last verdict, which ``_conclude`` sets right after calling this."""
    state = _STATE.get(open_id)
    last_event = state.last if state is not None else None
    last_workflow_id = state.last_workflow_id if state is not None else ""
    fresh = _RunState()
    fresh.last = last_event
    fresh.last_workflow_id = last_workflow_id
    _STATE[open_id] = fresh
