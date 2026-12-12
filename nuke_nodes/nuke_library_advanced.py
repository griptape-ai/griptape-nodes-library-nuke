from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast

from griptape_nodes.node_library.advanced_node_library import AdvancedNodeLibrary
from griptape_nodes.node_library.library_registry import Library, LibrarySchema
from griptape_nodes.retained_mode.events.app_events import WorkflowOpenedEvent
from griptape_nodes.retained_mode.events.base_events import AppPayload, RequestPayload, ResultPayload
from griptape_nodes.retained_mode.events.workflow_events import (
    PublishWorkflowRegisteredEventData,
    PublishWorkflowRequest,
    PublishWorkflowResultFailure,
)
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

from nuke_host_api import library_version
from nuke_host_api.execution_bridge import uninstall as uninstall_host_api_bridge
from nuke_host_api.handlers import ROUTES
from nuke_host_api.protocol import SUPPORTED_PROTOCOL_VERSIONS
from publish_gizmo.nuke_gizmo_publisher import NukeGizmoPublisher
from publish_gizmo.nuke_publish_options import get_nuke_publish_options

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from nuke_nodes.nuke_script_node import NukeScriptNode

logger = logging.getLogger("griptape_nodes")

PUBLISH_TARGET_ICON = "logos/nuke.png"


def _publish_workflow_request_handler(request: RequestPayload) -> ResultPayload:
    if not isinstance(request, PublishWorkflowRequest):
        msg = f"Expected PublishWorkflowRequest, got {type(request).__name__}"
        raise TypeError(msg)
    # The engine resolves a request named by id to its registry name before calling a publisher.
    if request.workflow_name is None:
        details = "Attempted to publish a workflow as a gizmo. Failed because the request names no workflow."
        return PublishWorkflowResultFailure(result_details=details)

    publisher = NukeGizmoPublisher(
        workflow_name=request.workflow_name,
        metadata=request.metadata,
        configuration=request.configuration,
    )
    return publisher.publish_workflow()


class NukeLibraryAdvanced(AdvancedNodeLibrary):
    def before_library_nodes_loaded(self, library_data: LibrarySchema, library: Library) -> None:  # noqa: ARG002
        msg = f"Starting to load nodes for '{library_data.name}' library..."
        logger.debug(msg)

    def after_library_nodes_loaded(self, library_data: LibrarySchema, library: Library) -> None:
        self._library = library
        GriptapeNodes.LibraryManager().on_register_event_handler(
            request_type=PublishWorkflowRequest,
            handler=_publish_workflow_request_handler,
            library_data=library_data,
            event_data=PublishWorkflowRegisteredEventData(
                start_flow_node_type="NukeStartFlow",
                start_flow_node_library_name=library_data.name,
                end_flow_node_type="NukeEndFlow",
                end_flow_node_library_name=library_data.name,
                get_publish_options=get_nuke_publish_options,
                display_name="Publish to Nuke Gizmo",
                description="Package the workflow as a versioned .gizmo installed into a Nuke plugin directory.",
                icon=PUBLISH_TARGET_ICON,
                configuration_node_type="NukeConfiguration",
                configuration_node_library_name=library_data.name,
            ),
        )

        logger.info("Nuke host API ready on protocol versions %s", list(SUPPORTED_PROTOCOL_VERSIONS))

    def before_library_unregistered(self, library_data: LibrarySchema, library: Library) -> None:  # noqa: ARG002
        # Keep the host claim across project-switch reloads so another client cannot take it.
        # The engine does not deregister execution listeners on reload.
        uninstall_host_api_bridge()
        # A reload may replace the manifest without restarting the process.
        library_version.reset()

    def get_app_event_listeners(
        self,
    ) -> list[tuple[type[AppPayload], Callable[[AppPayload], None] | Callable[[AppPayload], Awaitable[None]]]]:
        return [(WorkflowOpenedEvent, self._update_sidecar_warnings)]

    def _update_sidecar_warnings(self, event: AppPayload) -> None:
        if not isinstance(event, WorkflowOpenedEvent) or not self._library.has_node_type("NukeScriptNode"):
            return
        engine = GriptapeNodes.get_instance()
        workflow = engine.open_workflows.find(event.open_workflow.workflow_id)
        if workflow is None:
            return
        node_type = cast("type[NukeScriptNode]", self._library.get_node_class("NukeScriptNode"))
        with engine.bind_workflow(workflow):
            for node in workflow.objects.get_filtered_subset(type=node_type).values():
                node.refresh_annotation_warning_after_open()

    def get_request_handlers(
        self,
    ) -> list[
        tuple[
            type[RequestPayload],
            Callable[[RequestPayload], ResultPayload] | Callable[[RequestPayload], Awaitable[ResultPayload]],
        ]
    ]:
        return list(ROUTES)
