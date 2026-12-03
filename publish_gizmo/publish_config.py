"""Parameter names for the settings the last Nuke publish remembered.

The engine resolves these onto the workflow's Nuke Configuration node, and hands the current
values to the publisher as ``configuration``.
"""

from __future__ import annotations

GIZMO_INSTALL_PATH = "gizmo_install_path"
CUSTOM_GIZMO_PATH = "custom_gizmo_path"
GIZMO_PATH = "gizmo_path"
VERSION = "version"
