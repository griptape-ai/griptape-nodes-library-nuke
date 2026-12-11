"""The workflows the host's loads named, the only ones host verbs act on while the engine has others open.

A version 1 host holds at most one, because its loads replace; a multi-workflow host may hold
several. Functions take an optional ``selector`` naming one; omitted, it means the one loaded
workflow, and ``AmbiguousWorkflowError`` when there are several.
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


def _find(selector: str) -> LoadedWorkflow | None:
    """A selector may name either the open id or the registry name a load returned."""
    for loaded in all_loaded():
        if loaded.open_id == selector or loaded.name == selector:
            return loaded
    return None


def resolve(selector: str = "") -> LoadedWorkflow | None:
    """The workflow ``selector`` names, or, with none given, the one loaded workflow.

    Raises ``AmbiguousWorkflowError`` when no selector was given and more than one workflow is
    loaded. Returns None when the selector (or the lone loaded workflow) was closed elsewhere, or
    when the host loaded none at all.
    """
    if selector:
        return _find(selector)
    loaded = all_loaded()
    if len(loaded) > 1:
        raise AmbiguousWorkflowError(AMBIGUOUS_REASON)
    return loaded[0] if loaded else None


def emitted_by(open_id: str | None) -> LoadedWorkflow | None:
    """The loaded workflow that emitted work bound to ``open_id``. Never raises, because it runs in event callbacks.

    Work bound to no workflow belongs to the lone loaded workflow, as it did before several could
    be loaded; with several loaded it belongs to none of them.
    """
    if open_id:
        return _LOADED.get(open_id)
    loaded = all_loaded()
    return loaded[0] if len(loaded) == 1 else None


def current(selector: str = "") -> LoadedWorkflow | None:
    """The named (or the one) loaded workflow. See ``resolve`` for ``selector`` semantics."""
    return resolve(selector)


def workflow_id(selector: str = "") -> str:
    """The named (or the one) loaded workflow's registry name, else empty."""
    loaded = current(selector)
    if loaded is None:
        return ""
    return loaded.name


@contextmanager
def bound(selector: str = "") -> Iterator[None]:
    """Name the selected (or the one) loaded workflow on every request in the block. With none, name none."""
    runtime = _runtime(selector)
    if runtime is None:
        yield
        return
    with engine.bind_workflow(runtime):
        yield


async def flow_name(selector: str = "") -> str | None:
    """The selected (or the one) loaded workflow's top-level flow, or None when there isn't one."""
    if _runtime(selector) is None:
        return None
    with bound(selector):
        return await engine.top_level_flow_name()


async def declared_shape(selector: str = "") -> dict:
    """Read from the graph, not the registry's last-saved shape, so unsaved edits count; empty with none loaded or no Start or End node."""
    loaded = current(selector)
    if loaded is None:
        return {}
    with bound(selector):
        attempt = await engine.workflow_shape(loaded.name)
    if attempt.value is None:
        return {}
    return attempt.value.workflow_shape.model_dump()


async def running(selector: str = "") -> bool:
    """Whether the selected (or the one) loaded workflow is running. False when there isn't one."""
    if _runtime(selector) is None:
        return False
    with bound(selector):
        return await engine.is_running()


def emitted_elsewhere() -> bool:
    """True when the emitting work is bound to an open workflow that is none of the host's loaded ones."""
    emitter = getattr(bound_workflow.get(), "workflow_id", None)
    if emitter is None:
        return False
    return emitter not in _LOADED


def _runtime(selector: str = "") -> WorkflowRuntime | None:
    """Binding is best-effort: an ambiguous, unnamed selector binds nothing rather than raising.

    A handler that cares about the ambiguous case calls ``resolve``/``current`` itself with the
    same selector to build its own failure message; the generic binding step in ``dispatch.verb``
    must not crash just because more than one workflow happens to be loaded.
    """
    try:
        loaded = current(selector)
    except AmbiguousWorkflowError:
        return None
    if loaded is None:
        return None
    return engine.open_workflow(loaded.open_id)
