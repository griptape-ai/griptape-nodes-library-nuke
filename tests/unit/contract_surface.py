"""Read the host API's observable surface: names, fields, requiredness, enum members, descriptor keys."""

from __future__ import annotations

import dataclasses
import inspect
from typing import Any

from nuke_host_api import events, protocol, shape
from nuke_host_api.value_types import normalize_value

ENUM_CLASSES = (
    "Verb",
    "Notification",
    "NodeState",
    "ParameterSection",
    "ExecutionState",
    "ValueType",
    "DisconnectCause",
)


def current_surface() -> dict[str, Any]:
    return {
        "protocol_version": protocol.PROTOCOL_VERSION,
        "supported_protocol_versions": list(protocol.SUPPORTED_PROTOCOL_VERSIONS),
        "enums": {name: _members(getattr(protocol, name)) for name in ENUM_CLASSES},
        "payloads": {
            name: _fields(cls)
            for name, cls in sorted(inspect.getmembers(events, inspect.isclass))
            if name.startswith("Nuke") and dataclasses.is_dataclass(cls)
        },
        "value_descriptor_keys": sorted(normalize_value("text", "str")),
        "declared_parameter_keys": sorted(shape.declared_parameters({"Start Flow": {"topic": {"type": "str"}}})[0]),
    }


def _members(cls: type) -> dict[str, str]:
    return {key: value for key, value in vars(cls).items() if not key.startswith("_") and isinstance(value, str)}


def _fields(cls: type) -> dict[str, bool]:
    """Field name to whether it is required, for fields this library declares rather than the engine's bases."""
    own = {
        name
        for klass in cls.__mro__
        if klass.__name__.startswith("Nuke")
        for name in vars(klass).get("__annotations__", {})
    }
    return {
        field.name: field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING
        for field in dataclasses.fields(cls)
        if field.name in own
    }
