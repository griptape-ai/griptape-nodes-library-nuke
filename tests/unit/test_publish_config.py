from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from griptape_nodes.retained_mode.events.flow_events import GetTopLevelFlowResultSuccess

from publish_gizmo.publish_config import saved_publish_config

LEGACY = {
    "gizmo_install_path": "/opt/gizmos",
    "custom_gizmo_path": None,
    "gizmo_path": "/opt/wf_v4.gizmo",
    "version": 4,
}
UNWRITTEN = {"gizmo_install_path": None, "custom_gizmo_path": None, "gizmo_path": None, "version": None}


def _node(node_type: str, metadata: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(metadata={"node_type": node_type, **(metadata or {})})


@pytest.fixture
def top_level_nodes():
    """Stands in for the nodes of the bound workflow's top-level flow."""
    nodes: dict[str, SimpleNamespace] = {}
    with patch("publish_gizmo.publish_config.GriptapeNodes") as griptape_nodes:
        griptape_nodes.handle_request.return_value = GetTopLevelFlowResultSuccess(flow_name="main", result_details="ok")
        griptape_nodes.FlowManager.return_value.get_flow_by_name.return_value = SimpleNamespace(nodes=nodes)
        yield nodes


def test_a_written_configuration_node_wins_over_legacy_metadata(top_level_nodes) -> None:
    top_level_nodes["Start"] = _node("NukeStartFlow", {"publish_config": LEGACY})
    written = {**UNWRITTEN, "gizmo_path": "/opt/wf_v5.gizmo", "version": 5}

    assert saved_publish_config(written) == written


@pytest.mark.parametrize("configuration", [None, UNWRITTEN], ids=["no node", "node never written"])
def test_a_nuke_start_flow_publish_config_is_read_when_the_node_holds_nothing(top_level_nodes, configuration) -> None:
    top_level_nodes["Start"] = _node("NukeStartFlow", {"publish_config": LEGACY})

    assert saved_publish_config(configuration) == LEGACY


def test_another_start_nodes_publish_config_is_not_read(top_level_nodes) -> None:
    top_level_nodes["Start"] = _node("StartFlow", {"publish_config": LEGACY})

    assert saved_publish_config(UNWRITTEN) == {}


def test_a_never_published_workflow_remembers_nothing(top_level_nodes) -> None:
    top_level_nodes["Start"] = _node("NukeStartFlow")

    assert saved_publish_config(None) == {}
