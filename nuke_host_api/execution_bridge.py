"""Translate engine execution events into host notifications."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from griptape_nodes.retained_mode.events.execution_events import (
    ControlFlowCancelledEvent,
    ControlFlowResolvedEvent,
    InvolvedNodesEvent,
    NodeErrorEvent,
    NodeFinishProcessEvent,
    NodeResolvedEvent,
    NodeStartProcessEvent,
    NodeUnresolvedEvent,
    ParameterValueUpdateEvent,
)
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

from nuke_host_api import engine, loaded_workflow, notify, run_outcome
from nuke_host_api.events import (
    NukeExecutionNodesEvent,
    NukeExecutionStateEvent,
    NukeNodeStateEvent,
    NukeParameterValueEvent,
)
from nuke_host_api.protocol import NodeState
from nuke_host_api.value_types import CONTROL_PARAM_TYPE, UnrepresentableValueError, normalize_value

if TYPE_CHECKING:
    from collections.abc import Callable

    from griptape_nodes.retained_mode.events.base_events import ExecutionPayload

    from nuke_host_api.loaded_workflow import LoadedWorkflow

logger = logging.getLogger("griptape_nodes")


def _for_host(callback: Callable[[Any, LoadedWorkflow], None]) -> Callable[..., None]:
    """Call ``callback`` with the host's workflow each event belongs to, dropping events that are not the host's.

    An engine that names each event's workflow hands over the event's envelope, which carries it.
    An older one hands over the event alone, and the workflow is read from the binding, here on
    the emitting call stack.
    """

    def listener(received: Any) -> None:
        if engine.names_event_workflows():
            event = received.payload
            workflow = loaded_workflow.named_by_event(received.open_workflow_id)
        else:
            event = received
            workflow = loaded_workflow.bound_to_event()
        if workflow is not None:
            callback(event, workflow)

    return listener


class ExecutionBridge:
    def __init__(self) -> None:
        self._installed = False
        self._listeners: tuple[tuple[type[ExecutionPayload], Callable[..., None]], ...] = ()

    @property
    def installed(self) -> bool:
        return self._installed

    def _subscriptions(self) -> tuple[tuple[type[ExecutionPayload], Callable[[Any, LoadedWorkflow], None]], ...]:
        return (
            (NodeStartProcessEvent, self._on_node_start),
            (NodeFinishProcessEvent, self._on_node_finish),
            (NodeResolvedEvent, self._on_node_resolved),
            (NodeUnresolvedEvent, self._on_node_unresolved),
            (NodeErrorEvent, self._on_node_error),
            (ParameterValueUpdateEvent, self._on_parameter_value),
            (InvolvedNodesEvent, self._on_involved_nodes),
            (ControlFlowResolvedEvent, self._on_flow_resolved),
            (ControlFlowCancelledEvent, self._on_flow_cancelled),
        )

    def install(self) -> None:
        """Callbacks run synchronously on the emitting thread."""
        if self._installed:
            return

        event_manager = GriptapeNodes.EventManager()
        # Kept so teardown removes the same wrapper objects it added.
        self._listeners = tuple((event_type, _for_host(callback)) for event_type, callback in self._subscriptions())
        # Typed loosely because the oldest supported engine's method has no with_envelope.
        add_listener: Callable[..., None] = event_manager.add_listener_to_execution_event
        for event_type, listener in self._listeners:
            if engine.names_event_workflows():
                add_listener(event_type, listener, with_envelope=True)
            else:
                add_listener(event_type, listener)

        self._installed = True
        logger.info("Nuke host API: subscribed to %d execution event types", len(self._listeners))

    def uninstall(self) -> None:
        """Listeners outlive libraries and must be removed explicitly on reload."""
        if not self._installed:
            return

        event_manager = GriptapeNodes.EventManager()
        for event_type, listener in self._listeners:
            event_manager.remove_listener_for_execution_event(event_type, listener)

        self._listeners = ()
        self._installed = False
        logger.info("Nuke host API: unsubscribed from the execution event feed")

    def _emit(
        self,
        payload: NukeNodeStateEvent | NukeParameterValueEvent | NukeExecutionStateEvent | NukeExecutionNodesEvent,
    ) -> None:
        notify.publish(payload)

    def _emit_node_state(self, workflow: LoadedWorkflow, node_name: str, state: str, detail: str = "") -> None:
        self._emit(NukeNodeStateEvent(node_name=node_name, state=state, detail=detail, workflow_id=workflow.name))

    def _on_node_start(self, event: NodeStartProcessEvent, workflow: LoadedWorkflow) -> None:
        self._emit_node_state(workflow, event.node_name, NodeState.RUNNING)

    def _on_node_finish(self, event: NodeFinishProcessEvent, workflow: LoadedWorkflow) -> None:
        # Process completion precedes output publication; resolution is the host-visible state.
        self._emit_node_state(workflow, event.node_name, NodeState.RESOLVED)

    def _on_node_resolved(self, event: NodeResolvedEvent, workflow: LoadedWorkflow) -> None:
        run_outcome.note_node_resolved(workflow.outcome, event.node_name)
        self._emit_node_state(workflow, event.node_name, NodeState.RESOLVED)

    def _on_node_unresolved(self, event: NodeUnresolvedEvent, workflow: LoadedWorkflow) -> None:
        self._emit_node_state(workflow, event.node_name, NodeState.UNRESOLVED)

    def _on_node_error(self, event: NodeErrorEvent, workflow: LoadedWorkflow) -> None:
        run_outcome.note_node_error(workflow.outcome, event.error_message)
        self._emit_node_state(workflow, event.node_name, NodeState.FAILED, event.error_message)

    def _on_parameter_value(self, event: ParameterValueUpdateEvent, workflow: LoadedWorkflow) -> None:
        """Drop control wiring and values with no host form; a bulk read reports the latter as unavailable."""
        if event.data_type == CONTROL_PARAM_TYPE:
            return

        try:
            descriptor = normalize_value(event.value, event.data_type)
        except UnrepresentableValueError as e:
            logger.debug("Not notifying %s.%s: %s", event.node_name, event.parameter_name, e)
            return
        self._emit(
            NukeParameterValueEvent(
                node_name=event.node_name,
                parameter_name=event.parameter_name,
                value=descriptor,
                workflow_id=workflow.name,
            )
        )

    def _on_involved_nodes(self, event: InvolvedNodesEvent, workflow: LoadedWorkflow) -> None:
        self._emit(NukeExecutionNodesEvent(involved_nodes=list(event.involved_nodes), workflow_id=workflow.name))

    def _on_flow_resolved(self, event: ControlFlowResolvedEvent, workflow: LoadedWorkflow) -> None:
        """Carries no outcome, so an editor run's verdict rests on node errors seen since the last one."""
        verdict = run_outcome.on_resolved(workflow.outcome, event.end_node_name, workflow.name)
        if verdict is not None:
            self._emit(verdict)

    def _on_flow_cancelled(self, event: ControlFlowCancelledEvent, workflow: LoadedWorkflow) -> None:
        detail = str(event.result_details) if event.result_details else "Workflow cancelled."
        verdict = run_outcome.on_cancelled(workflow.outcome, detail, workflow.name)
        if verdict is not None:
            self._emit(verdict)


# Process-wide so connect handlers can install it and library teardown can remove it.
_BRIDGE = ExecutionBridge()


def ensure_installed() -> None:
    """Install once because the engine exposes no disconnect signal for reference counting."""
    _BRIDGE.install()


def uninstall() -> None:
    """Remove the process-wide listener to prevent duplicate notifications after reload."""
    _BRIDGE.uninstall()


def is_installed() -> bool:
    return _BRIDGE.installed
