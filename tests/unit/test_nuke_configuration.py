from __future__ import annotations

from typing import TYPE_CHECKING

from griptape_nodes.exe_types.core_types import Parameter, ParameterMode
from griptape_nodes.exe_types.node_types import ConfigurationNode

from nuke_nodes.nuke_configuration import NukeConfiguration
from publish_gizmo.publish_config import (
    CUSTOM_GIZMO_PATH,
    GIZMO_INSTALL_PATH,
    GIZMO_PATH,
    VERSION,
)

if TYPE_CHECKING:
    import pytest


def test_the_nuke_configuration_node_holds_every_remembered_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    # Building a real node boots the engine, which unit tests must not do.
    added: list[Parameter] = []
    monkeypatch.setattr(ConfigurationNode, "__init__", lambda self, name, metadata=None: None)  # noqa: ARG005
    monkeypatch.setattr(NukeConfiguration, "add_parameter", lambda self, parameter: added.append(parameter))  # noqa: ARG005

    NukeConfiguration(name="Nuke Configuration")

    assert issubclass(NukeConfiguration, ConfigurationNode)
    assert {p.name for p in added} == {GIZMO_INSTALL_PATH, CUSTOM_GIZMO_PATH, GIZMO_PATH, VERSION}
    assert all(p.allowed_modes == {ParameterMode.PROPERTY} for p in added)
