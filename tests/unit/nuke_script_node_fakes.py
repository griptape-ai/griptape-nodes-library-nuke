from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

from griptape_nodes.exe_types.core_types import NodeMessageResult, Parameter, ParameterMessage
from griptape_nodes.retained_mode.events.config_events import (
    GetConfigValueRequest,
    GetConfigValueResultFailure,
    GetConfigValueResultSuccess,
)
from griptape_nodes.retained_mode.events.secrets_events import (
    GetSecretValueRequest,
    GetSecretValueResultSuccess,
)

from nuke_nodes.nuke_script_node import NukeScriptNode


def answer_config_requests(
    settings: dict[str, Any],
) -> Callable[[object], GetConfigValueResultSuccess | GetConfigValueResultFailure | GetSecretValueResultSuccess]:
    def handle_request(
        request: object,
    ) -> GetConfigValueResultSuccess | GetConfigValueResultFailure | GetSecretValueResultSuccess:
        if isinstance(request, GetSecretValueRequest):
            return GetSecretValueResultSuccess(value=None, result_details="No test secret configured")
        assert isinstance(request, GetConfigValueRequest)
        if request.category_and_key not in settings:
            return GetConfigValueResultFailure(result_details="Setting not found")
        return GetConfigValueResultSuccess(value=settings[request.category_and_key], result_details="Setting found")

    return handle_request


def click_open_in_nuke(node: Any) -> NodeMessageResult:
    """Click Open in Nuke and wait for any version probe it starts."""
    result = node._open_in_nuke(MagicMock(), MagicMock())
    if node._version_probe is not None:
        node._version_probe.join()
    return result


def make_nuke_script_node() -> Any:
    """Create a Nuke Script node without starting the engine."""
    parameters: dict[str, Parameter] = {}
    stub = type(
        "NukeScriptNodeStub", (NukeScriptNode,), {"parameters": property(lambda self: list(parameters.values()))}
    )
    node = stub.__new__(stub)
    node._dynamic_param_names = []
    node._dynamic_group_names = []
    node._annotation_warning = ParameterMessage(name="annotation_warning", variant="warning", value="", hide=True)
    node._installation_config_error = ParameterMessage(
        name="installation_config_error", variant="error", value="", hide=True
    )
    node._open_in_nuke_error = ParameterMessage(name="open_in_nuke_error", variant="error", value="", hide=True)
    node._version_probe = None
    node._pending_click = None
    node.emit_parameter_changes = MagicMock()
    node.metadata = {}
    node.parameter_output_values = MagicMock()
    node.name = "NukeScriptNode1"
    node._engine = MagicMock()
    node.add_parameter = MagicMock(side_effect=lambda parameter: parameters.__setitem__(parameter.name, parameter))
    node.add_node_element = MagicMock()
    node.remove_parameter_element_by_name = MagicMock(side_effect=lambda name: parameters.pop(name, None))
    node.get_parameter_by_name = MagicMock(side_effect=parameters.get)
    node.get_parameter_value = MagicMock(return_value=None)
    node._clear_execution_status = MagicMock()
    node._set_status_results = MagicMock()
    node._handle_failure_exception = MagicMock()
    node._create_status_parameters = MagicMock()
    return node
