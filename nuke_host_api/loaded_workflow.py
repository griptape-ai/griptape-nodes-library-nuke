"""The workflows the host's loads named, the only ones host verbs act on while the engine has others open.

A version 1 host holds at most one, because its loads replace; a multi-workflow host may hold
several, one per registry name. Each record owns its run's state, so forgetting or reloading a
workflow drops that state with it.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nuke_host_api import engine, host_claim, run_outcome
from nuke_host_api.protocol import MULTI_WORKFLOW_PROTOCOL_VERSION

if TYPE_CHECKING:
    from collections.abc import Iterator

    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


@dataclass
class RunSlot:
    """The host's run of one loaded workflow: the detached start, its reservation, and the cancels in flight."""

    task: asyncio.Task[None] | None = None
    reserved: bool = False
    cancels: set[asyncio.Task[Any]] = field(default_factory=set)


@dataclass(frozen=True)
class LoadedWorkflow:
    """Opening a template makes a copy with its own id, so the open id and registry name can differ."""

    open_id: str
    name: str
    # False for a workflow the host found open, such as an editor tab, which the host never closes.
    opened_by_host: bool
    run: RunSlot = field(default_factory=RunSlot, compare=False, repr=False)
    outcome: run_outcome.RunOutcome = field(default_factory=run_outcome.RunOutcome, compare=False, repr=False)


class AmbiguousWorkflowError(Exception):
    """More than one workflow is loaded and the caller named none."""


# Keyed by open_id, since that is what identifies one loaded copy even when two loads share a name.
_LOADED: dict[str, LoadedWorkflow] = {}

# What an execution event belongs to when an engine that can't name its workflow emits it bound to
# nothing. That engine serves only version 1, which holds at most one workflow, so this stands in
# for the single slot that tracked such events before several workflows could be loaded.
_UNATTRIBUTED = LoadedWorkflow(open_id="", name="", opened_by_host=False)


def record(open_id: str, name: str, *, opened_by_host: bool) -> LoadedWorkflow:
    loaded = LoadedWorkflow(open_id=open_id, name=name, opened_by_host=opened_by_host)
    _LOADED[open_id] = loaded
    return loaded


def forget(open_id: str) -> None:
    _LOADED.pop(open_id, None)


def forget_all() -> None:
    global _UNATTRIBUTED  # noqa: PLW0603
    _LOADED.clear()
    _UNATTRIBUTED = LoadedWorkflow(open_id="", name="", opened_by_host=False)


def unattributed() -> LoadedWorkflow:
    return _UNATTRIBUTED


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
        raise AmbiguousWorkflowError(ambiguous_reason())
    return loaded[0] if loaded else None


def ambiguous_reason() -> str:
    if host_claim.negotiated_version() >= MULTI_WORKFLOW_PROTOCOL_VERSION:
        return "more than one workflow is loaded, so the request must name one with workflow_id."
    # Only a host on a later version can have loaded several; this one cannot name one, but its
    # load replaces them all.
    return (
        "a host on a later protocol version loaded more than one workflow. "
        "Load the one you want with NukeLoadWorkflowRequest, which replaces them."
    )


def not_loaded_reason(workflow_id: str) -> str:
    loaded = all_loaded()
    if workflow_id and loaded:
        names = " or ".join(f"'{entry.name}'" for entry in loaded)
        return f"the engine has {names} loaded, not '{workflow_id}'. Load it with NukeLoadWorkflowRequest first."
    return "no workflow is loaded. Load one with NukeLoadWorkflowRequest."


def named_by_event(workflow_id: str | None) -> LoadedWorkflow | None:
    """The loaded workflow an execution event names, or None when the event is not the host's."""
    if not workflow_id:
        return None
    return _LOADED.get(workflow_id)


def bound_to_event() -> LoadedWorkflow | None:
    """The loaded workflow an execution event belongs to, on an engine that can't name it.

    Read from the binding in the listener callback. Work bound to no workflow belongs to the lone
    loaded workflow, or with none loaded to ``_UNATTRIBUTED``.
    """
    workflow_id = engine.bound_workflow_id()
    if workflow_id:
        return _LOADED.get(workflow_id)
    loaded = all_loaded()
    return loaded[0] if len(loaded) == 1 else _UNATTRIBUTED


@contextmanager
def bound(loaded: LoadedWorkflow | None = None) -> Iterator[None]:
    """Name the workflow, or the one loaded workflow, on every request in the block. With none, name none."""
    runtime = _runtime(loaded)
    if runtime is None:
        yield
        return
    with engine.bind_workflow(runtime):
        yield


async def flow_name(loaded: LoadedWorkflow) -> str | None:
    """The workflow's top-level flow, or None when it was closed elsewhere."""
    if _runtime(loaded) is None:
        return None
    with bound(loaded):
        return await engine.top_level_flow_name()


async def declared_shape(loaded: LoadedWorkflow) -> dict:
    """Read from the graph, not the registry's last-saved shape, so unsaved edits count; empty with no Start or End node."""
    if _runtime(loaded) is None:
        return {}
    with bound(loaded):
        attempt = await engine.workflow_shape(loaded.name)
    if attempt.value is None:
        return {}
    return attempt.value.workflow_shape.model_dump()


async def running(loaded: LoadedWorkflow) -> bool:
    """Whether the engine is running the workflow. False when it was closed elsewhere."""
    if _runtime(loaded) is None:
        return False
    with bound(loaded):
        return await engine.is_running()


def _runtime(loaded: LoadedWorkflow | None) -> WorkflowRuntime | None:
    """Never raises: with several loaded and none named there is no one workflow, and handlers report that themselves."""
    if loaded is None:
        try:
            loaded = resolve()
        except AmbiguousWorkflowError:
            return None
    if loaded is None:
        return None
    return engine.open_workflow(loaded.open_id)
