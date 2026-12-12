"""The workflows the host's loads named, the only ones host verbs act on while the engine has others open.

A version 1 host holds at most one, because its loads replace; a multi-workflow host may hold
several, one per registry name.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from griptape_nodes.retained_mode.runtime.binding import bound_workflow

from nuke_host_api import engine

if TYPE_CHECKING:
    from collections.abc import Iterator

    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


@dataclass(frozen=True)
class LoadedWorkflow:
    """Opening a template makes a copy with its own id, so the open id and registry name can differ."""

    open_id: str
    name: str
    # False for a workflow the host found open, such as an editor tab, which the host never closes.
    opened_by_host: bool


AMBIGUOUS_REASON = "more than one workflow is loaded, so the request must name one with workflow_id."


class AmbiguousWorkflowError(Exception):
    """More than one workflow is loaded and the caller named none."""


# Keyed by open_id, since that is what identifies one loaded copy even when two loads share a name.
_LOADED: dict[str, LoadedWorkflow] = {}


def record(open_id: str, name: str, *, opened_by_host: bool) -> None:
    _LOADED[open_id] = LoadedWorkflow(open_id=open_id, name=name, opened_by_host=opened_by_host)


def forget(open_id: str) -> None:
    _LOADED.pop(open_id, None)


def forget_all() -> None:
    _LOADED.clear()


def all_loaded() -> list[LoadedWorkflow]:
    """Every workflow the host has loaded that is still open elsewhere, dropping ones closed out from under it."""
    return [loaded for loaded in _LOADED.values() if engine.open_workflow(loaded.open_id) is not None]


def resolve(workflow_id: str = "") -> LoadedWorkflow | None:
    """The loaded workflow a request's ``workflow_id`` names, or, with none given, the one loaded workflow.

    Raises ``AmbiguousWorkflowError`` when none is named and several are loaded. Returns None when
    the named workflow is not loaded, or was closed elsewhere, and when the host loaded none.
    """
    if workflow_id:
        # A request names a workflow by its registry name, which picks out one loaded workflow only
        # because a host holds one copy per name: loading a name again reloads it. Two copies of one
        # template, such as one per shot, would share a name, and need a per-copy id in the load
        # result for requests and notifications to tell them apart.
        return next((loaded for loaded in all_loaded() if loaded.name == workflow_id), None)
    loaded = all_loaded()
    if len(loaded) > 1:
        raise AmbiguousWorkflowError(AMBIGUOUS_REASON)
    return loaded[0] if loaded else None


def current(workflow_id: str = "") -> LoadedWorkflow | None:
    return resolve(workflow_id)


def emitted_by(open_id: str | None) -> LoadedWorkflow | None:
    """The loaded workflow that emitted work bound to ``open_id``. Never raises, because it runs in event callbacks.

    Work bound to no workflow belongs to the lone loaded workflow, as it did before several could
    be loaded; with several loaded it belongs to none of them.
    """
    if open_id:
        return _LOADED.get(open_id)
    loaded = all_loaded()
    return loaded[0] if len(loaded) == 1 else None


# The functions below are this library's own, so they take an open id; empty means the one loaded workflow.


@contextmanager
def bound(open_id: str = "") -> Iterator[None]:
    """Name the workflow on every request in the block. With none, name none."""
    runtime = _runtime(open_id)
    if runtime is None:
        yield
        return
    with engine.bind_workflow(runtime):
        yield


async def flow_name(open_id: str = "") -> str | None:
    """The workflow's top-level flow, or None when there isn't one."""
    if _runtime(open_id) is None:
        return None
    with bound(open_id):
        return await engine.top_level_flow_name()


async def declared_shape(open_id: str = "") -> dict:
    """Read from the graph, not the registry's last-saved shape, so unsaved edits count; empty with none loaded or no Start or End node."""
    loaded = _entry(open_id)
    if loaded is None:
        return {}
    with bound(loaded.open_id):
        attempt = await engine.workflow_shape(loaded.name)
    if attempt.value is None:
        return {}
    return attempt.value.workflow_shape.model_dump()


async def running(open_id: str = "") -> bool:
    """Whether the workflow is running. False when there isn't one."""
    if _runtime(open_id) is None:
        return False
    with bound(open_id):
        return await engine.is_running()


def emitted_elsewhere() -> bool:
    """True when the emitting work is bound to an open workflow that is none of the host's loaded ones."""
    emitter = getattr(bound_workflow.get(), "workflow_id", None)
    if emitter is None:
        return False
    return emitter not in _LOADED


def _entry(open_id: str) -> LoadedWorkflow | None:
    """Never raises: with several loaded and none named there is no one workflow, and handlers report that themselves."""
    if open_id:
        loaded = _LOADED.get(open_id)
        return loaded if loaded is not None and engine.open_workflow(open_id) is not None else None
    try:
        return resolve()
    except AmbiguousWorkflowError:
        return None


def _runtime(open_id: str) -> WorkflowRuntime | None:
    loaded = _entry(open_id)
    return engine.open_workflow(loaded.open_id) if loaded is not None else None
