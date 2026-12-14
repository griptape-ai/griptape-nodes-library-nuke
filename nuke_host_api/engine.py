"""Narrow shared engine queries for host handlers."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.node_library.workflow_registry import WorkflowRegistry
from griptape_nodes.retained_mode.events.app_events import (
    AppJoinSessionRequest,
    AppJoinSessionResultSuccess,
    AppLeaveSessionRequest,
    AppLeaveSessionResultSuccess,
    GetEngineNameRequest,
    GetEngineNameResultSuccess,
    GetEngineVersionRequest,
    GetEngineVersionResultSuccess,
)
from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultPayload
from griptape_nodes.retained_mode.events.execution_events import (
    GetFlowStateRequest,
    GetFlowStateResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import (
    GetTopLevelFlowRequest,
    GetTopLevelFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.workflow_events import (
    GetWorkflowShapeRequest,
    GetWorkflowShapeResultSuccess,
    ListAllWorkflowsRequest,
    ListAllWorkflowsResultSuccess,
)
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes
from griptape_nodes.retained_mode.managers import event_manager as _event_manager
from griptape_nodes.retained_mode.runtime.binding import bound_workflow

from nuke_host_api.protocol import MULTI_WORKFLOW_PROTOCOL_VERSION, SUPPORTED_PROTOCOL_VERSIONS

# None on engines before the accessor existed; they are still supported, at protocol version 1.
_envelope_workflow_id: Callable[[], str | None] | None = getattr(
    _event_manager, "current_execution_event_workflow_id", None
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")

HOST_CLIENT_TYPE = "nuke"


@dataclass(frozen=True)
class Attempt[S: ResultPayload]:
    """A narrowed success payload and the engine's result details."""

    value: S | None
    details: str


async def request[S: ResultPayload](payload: RequestPayload, success: type[S]) -> Attempt[S]:
    """Await the engine so a long request never occupies the loop the engine publishes events on."""
    result = await GriptapeNodes.ahandle_request(payload)
    details = str(result.result_details)
    if isinstance(result, success):
        return Attempt(result, details)
    return Attempt(None, details)


def event_topic() -> str:
    """Return the app layer's response topic, which hosts cannot derive."""
    active_session = session_id()
    if active_session:
        return f"sessions/{active_session}/response"
    active_engine = engine_id()
    if active_engine:
        return f"engines/{active_engine}/response"
    return "response"


async def engine_version() -> str:
    """Return the engine's version, or "unknown" when it will not say."""
    attempt = await request(GetEngineVersionRequest(), GetEngineVersionResultSuccess)
    if attempt.value is None:
        return "unknown"
    return f"{attempt.value.major}.{attempt.value.minor}.{attempt.value.patch}"


def engine_id() -> str:
    """Return the engine's own id, or empty when the engine has not set one."""
    return GriptapeNodes.get_engine_id() or ""


def session_id() -> str:
    """Return the current session's id, or empty when no session is open."""
    return GriptapeNodes.get_session_id() or ""


async def join_session_as_host(client_id: str) -> None:
    """List the host on the active session so discovery shows who holds the engine; a host never opens one."""
    active_session = session_id()
    if not active_session:
        logger.debug("Nuke host API: no active session to list %s on", client_id)
        return
    attempt = await request(
        AppJoinSessionRequest(
            session_id=active_session, client_id=client_id, client_type=HOST_CLIENT_TYPE, client_label=client_id
        ),
        AppJoinSessionResultSuccess,
    )
    if attempt.value is None:
        logger.warning("Nuke host API: could not join session %s as %s: %s", active_session, client_id, attempt.details)


async def leave_session_as_host(client_id: str) -> None:
    """Delist a displaced host; nothing to do when no session was ever opened."""
    attempt = await request(AppLeaveSessionRequest(client_id=client_id), AppLeaveSessionResultSuccess)
    if attempt.value is None:
        logger.debug("Nuke host API: could not delist %s: %s", client_id, attempt.details)


async def engine_name() -> str:
    """Empty is reserved for an engine name lookup failure."""
    attempt = await request(GetEngineNameRequest(), GetEngineNameResultSuccess)
    if attempt.value is None:
        return ""
    return attempt.value.engine_name


async def top_level_flow_name() -> str | None:
    """Resolve the flow name because flow-state and cancellation requests reject null names."""
    attempt = await request(GetTopLevelFlowRequest(), GetTopLevelFlowResultSuccess)
    if attempt.value is None:
        return None
    return attempt.value.flow_name


def open_workflow(open_id: str) -> WorkflowRuntime | None:
    return GriptapeNodes.get_instance().open_workflows.find(open_id)


def bind_workflow(workflow: WorkflowRuntime) -> AbstractContextManager[None]:
    """Name the workflow for every request in the block, which the engine needs once several are open."""
    return GriptapeNodes.get_instance().bind_workflow(workflow)


async def workflow_table() -> dict | None:
    """Return the engine's raw workflow dict, or None if the engine refused."""
    attempt = await request(ListAllWorkflowsRequest(), ListAllWorkflowsResultSuccess)
    if attempt.value is None:
        return None
    return attempt.value.workflows


def library_workflow_owners() -> dict[Path, str]:
    """Map each library-provided workflow file to the library that provides it."""
    # The registry does not record the providing library, so rebuild the two lists the engine
    # registers library workflows from: each library's `workflows` and its workflow nodes' files.
    owners: dict[Path, str] = {}
    library_manager = GriptapeNodes.LibraryManager()
    for library_name in LibraryRegistry.list_libraries():
        library_info = library_manager.get_library_info_by_library_name(library_name)
        if library_info is None:
            continue
        try:
            declared = LibraryRegistry.get_library(name=library_name).get_library_data().workflows or []
        except KeyError:
            declared = []
        base_dir = Path(library_info.library_path).parent
        files = [base_dir / workflow for workflow in declared]
        files.extend(Path(node_class.workflow_file_path) for node_class in library_info.workflow_node_classes)
        for file in files:
            # Two libraries listing one file is ambiguous; the first one listed keeps it.
            owners.setdefault(file.resolve(), library_name)
    return owners


def workflow_file(file_path: str) -> Path:
    """Resolve a registry file path, which is workspace-relative, to compare with a library's files."""
    return Path(WorkflowRegistry.get_complete_file_path(file_path)).resolve()


@dataclass(frozen=True)
class WorkflowLookup:
    """Distinguish an unreadable registry from an unknown ID."""

    entry: dict | None
    registry_readable: bool


async def lookup_workflow(workflow_id: str) -> WorkflowLookup:
    """Look one id up in the engine's registry, distinguishing why it was not found."""
    table = await workflow_table()
    if table is None:
        return WorkflowLookup(entry=None, registry_readable=False)
    entry = table.get(workflow_id)
    return WorkflowLookup(entry=entry if isinstance(entry, dict) else None, registry_readable=True)


async def workflow_shape(workflow_name: str) -> Attempt[GetWorkflowShapeResultSuccess]:
    """The bound workflow's inputs and outputs as its graph stands now; the name only labels messages."""
    return await request(GetWorkflowShapeRequest(workflow_name=workflow_name), GetWorkflowShapeResultSuccess)


async def flow_state(flow_name: str) -> Attempt[GetFlowStateResultSuccess]:
    return await request(GetFlowStateRequest(flow_name=flow_name), GetFlowStateResultSuccess)


def flow_is_running(state: GetFlowStateResultSuccess) -> bool:
    return bool(state.resolving_nodes or state.control_nodes)


async def is_running() -> bool:
    flow_name = await top_level_flow_name()
    if flow_name is None:
        return False
    attempt = await flow_state(flow_name)
    if attempt.value is None:
        return False
    return flow_is_running(attempt.value)


async def any_workflow_running() -> bool:
    """Whether any open workflow is running, an editor tab's included."""
    for workflow in GriptapeNodes.get_instance().open_workflows.all_open():
        with bind_workflow(workflow):
            if await is_running():
                return True
    return False


def names_event_workflows() -> bool:
    """Whether the engine tells a listener which workflow each execution event belongs to."""
    return _envelope_workflow_id is not None


def offered_protocol_versions() -> tuple[int, ...]:
    """The versions this engine can serve: several loaded workflows need to know which one each event is from."""
    if names_event_workflows():
        return SUPPORTED_PROTOCOL_VERSIONS
    return tuple(version for version in SUPPORTED_PROTOCOL_VERSIONS if version < MULTI_WORKFLOW_PROTOCOL_VERSION)


def event_workflow_id() -> str | None:
    """The open workflow of the execution event being handed to listeners. Read it in the listener callback.

    Without the engine's accessor this falls back to the workflow bound on the emitting call stack,
    which an event a worker relays does not have.
    """
    if _envelope_workflow_id is not None:
        return _envelope_workflow_id()
    return getattr(bound_workflow.get(), "workflow_id", None)
