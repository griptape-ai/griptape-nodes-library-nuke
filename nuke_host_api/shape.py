"""Project engine workflow shapes into host-visible parameters."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from griptape_nodes.node_library.workflow_registry import WorkflowRegistry

from nuke_host_api.value_types import (
    CONTROL_PARAM_TYPE,
    UnrepresentableValueError,
    is_list_type,
    is_sequence_type,
    normalize_value,
    value_type_for_engine_type,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger("griptape_nodes")


def workflow_shape(entry: dict) -> dict:
    """Accept engine shapes encoded as dictionaries, JSON strings, or missing values."""
    raw_shape = entry.get("workflow_shape")
    if isinstance(raw_shape, dict):
        return raw_shape
    if isinstance(raw_shape, str) and raw_shape.strip():
        try:
            parsed = json.loads(raw_shape)
        except json.JSONDecodeError:
            logger.warning("Could not parse workflow_shape JSON; reporting no parameters.")
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def is_runnable(entry: dict) -> tuple[bool, str]:
    """Reject stale registry entries because ``is_saved`` remains true after file deletion."""
    if not workflow_shape(entry):
        return False, "No declared input/output shape, so a host cannot drive it."

    file_path = entry.get("file_path")
    if not file_path:
        return False, "The registry has no file path for this workflow."

    # Registry paths are workspace-relative.
    absolute_path = Path(WorkflowRegistry.get_complete_file_path(str(file_path)))
    if not absolute_path.exists():
        return False, f"The workflow file is missing from disk: {absolute_path}"

    return True, ""


def data_parameters(section: object) -> Iterator[tuple[str, str, dict]]:
    """Exclude control-flow parameters from the shared publication and allow-list projection."""
    if not isinstance(section, dict):
        return
    for node_name, parameters in section.items():
        if not isinstance(parameters, dict):
            continue
        for parameter_name, parameter in parameters.items():
            if not isinstance(parameter, dict):
                continue
            if parameter.get("type") == CONTROL_PARAM_TYPE:
                continue
            yield str(node_name), str(parameter_name), parameter


def declared_parameters(section: object) -> list[dict[str, Any]]:
    """Narrow the engine's parameter dicts into named host fields."""
    return [
        _declared_parameter(node_name, parameter_name, parameter)
        for node_name, parameter_name, parameter in data_parameters(section)
    ]


def _declared_parameter(node_name: str, parameter_name: str, parameter: dict) -> dict[str, Any]:
    ui_options = parameter.get("ui_options")
    if not isinstance(ui_options, dict):
        ui_options = {}
    choices = ui_options.get("simple_dropdown")
    return {
        "node": node_name,
        "parameter": parameter_name,
        # `node` is separate; prefixing it would repeat the node in knob labels.
        "name": str(ui_options.get("display_name") or parameter_name),
        "type": value_type_for_engine_type(parameter.get("type")),
        "is_list": is_list_type(parameter.get("type")),
        "is_sequence": is_sequence_type(parameter.get("type")),
        "default_value": _default_value(parameter),
        "choices": list(choices) if isinstance(choices, list) else [],
        # Rendered by the engine's `FileFormat` trait; the editor copies it onto a Start Flow parameter.
        "file_format": _file_format(ui_options.get("file_format")),
        "tooltip": str(parameter.get("tooltip") or ""),
        "settable": bool(parameter.get("settable", True)),
        # `hide_property` leaves a connectable port, which a knob cannot represent.
        "hidden": bool(ui_options.get("hide", False)),
        "multiline": bool(ui_options.get("multiline", False)),
    }


FILE_FORMAT_KINDS = frozenset({"image", "video", "audio", "threed"})


def _file_format(value: object) -> str | None:
    """Narrow to the documented kinds, so a kind a newer engine adds reads as unmarked."""
    if value not in FILE_FORMAT_KINDS:
        return None
    return str(value)


def _default_value(parameter: dict) -> Any:
    """Same shape as a value descriptor's ``value``, so one host parser reads both."""
    try:
        return normalize_value(parameter.get("default_value"), parameter.get("type"))["value"]
    except UnrepresentableValueError:
        return [] if is_list_type(parameter.get("type")) else None


def with_saved_defaults(live_shape: dict, saved_shape: dict) -> dict:
    """Restore each input's saved default, since the live graph reports a Start Flow parameter's current value as its default."""
    live_inputs = live_shape.get("inputs")
    saved_inputs = saved_shape.get("inputs")
    if not isinstance(live_inputs, dict) or not isinstance(saved_inputs, dict):
        return live_shape
    inputs: dict = {}
    for node_name, parameters in live_inputs.items():
        saved_parameters = saved_inputs.get(node_name)
        if not isinstance(parameters, dict) or not isinstance(saved_parameters, dict):
            inputs[node_name] = parameters
            continue
        inputs[node_name] = {}
        for parameter_name, parameter in parameters.items():
            saved = saved_parameters.get(parameter_name)
            if isinstance(parameter, dict) and isinstance(saved, dict) and "default_value" in saved:
                parameter = {**parameter, "default_value": saved["default_value"]}
            inputs[node_name][parameter_name] = parameter
    return {**live_shape, "inputs": inputs}


def end_node_names(declared_shape: dict) -> frozenset[str]:
    """Nodes whose outputs the workflow declares."""
    outputs = declared_shape.get("outputs")
    if not isinstance(outputs, dict):
        return frozenset()
    return frozenset(str(node_name) for node_name in outputs)


def input_parameter_types(declared_shape: dict) -> dict[tuple[str, str], str | None]:
    """Declared engine type by (node, parameter). Avoids normalizing defaults, which issues engine requests."""
    return {
        (node_name, parameter_name): parameter.get("type")
        for node_name, parameter_name, parameter in data_parameters(declared_shape.get("inputs"))
    }
