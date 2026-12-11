"""Settings the last Nuke publish remembered, and the parameter names they are kept under."""

from __future__ import annotations

from typing import Any

from griptape_nodes.retained_mode.events.flow_events import GetTopLevelFlowRequest, GetTopLevelFlowResultSuccess
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

GIZMO_INSTALL_PATH = "gizmo_install_path"
CUSTOM_GIZMO_PATH = "custom_gizmo_path"
GIZMO_PATH = "gizmo_path"
VERSION = "version"

LEGACY_START_FLOW_NODE_TYPE = "NukeStartFlow"
LEGACY_PUBLISH_CONFIG_KEY = "publish_config"


def saved_publish_config(configuration: dict[str, Any] | None) -> dict[str, Any]:
    """The settings the last publish remembered, or an empty dict if this workflow was never published."""
    # The engine creates the Nuke Configuration node before a publish runs, so a node holding
    # only None means no publish has written to it yet -- the same as there being no node.
    if configuration and any(value is not None for value in configuration.values()):
        return configuration
    return _legacy_publish_config()


def _legacy_publish_config() -> dict[str, Any]:
    # Before the Nuke Configuration node existed, a publish kept its settings in the Nuke Start
    # Flow node's metadata. The engine leaves reading that to the library.
    result = GriptapeNodes.handle_request(GetTopLevelFlowRequest())
    if not isinstance(result, GetTopLevelFlowResultSuccess) or result.flow_name is None:
        return {}
    control_flow = GriptapeNodes.FlowManager().get_flow_by_name(result.flow_name)
    for node in control_flow.nodes.values():
        if node.metadata.get("node_type") != LEGACY_START_FLOW_NODE_TYPE:
            continue
        legacy = node.metadata.get(LEGACY_PUBLISH_CONFIG_KEY)
        if isinstance(legacy, dict):
            return legacy
    return {}
