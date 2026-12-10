from __future__ import annotations

import ctypes
import dataclasses
import enum
import os
import re
import shlex
import sys
from collections.abc import Callable
from pathlib import Path, PurePath
from typing import Any

_INSTALLATIONS_SETTING = "nuke.installations"
_JSON_TYPES = {bool: "a boolean", int: "a number", float: "a number", list: "an array", dict: "an object"}
_INSTALLATION_FIELD_REPAIRS = {
    "launch_args": 'use "launch_args": "nuke-16" or omit the field to use the launch mode\'s default',
    "executable_path": (
        'use an absolute path such as "executable_path": "/opt/Nuke16.0/Nuke16.0", '
        "or omit the field for a Rez or custom wrapper"
    ),
}


class NukeInstallationConfigError(ValueError):
    """An invalid Nuke installation setting with instructions to fix it."""


def _read_installation_string(settings: dict[str, Any], display_name: str, field: str) -> str:
    value = settings.get(field)
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    actual_type = _JSON_TYPES.get(type(value), f"a value of type {type(value).__name__}")
    raise NukeInstallationConfigError(
        f"Nuke installation {display_name!r} in {_INSTALLATIONS_SETTING}: "
        f"{field} must be a JSON string; found {actual_type}. "
        f"In griptape_nodes_config.json, {_INSTALLATION_FIELD_REPAIRS[field]}. "
        "Restart the engine, then click Refresh UI."
    )


def _supported_major(major: int) -> int:
    return major if 10 <= major <= 30 else 0


def parse_nuke_version_output(output: str) -> int:
    """Return the Nuke major version from `nuke --version` output, or 0."""
    match = re.search(r"^Nuke ([0-9]+)\.[0-9]+v[0-9]+\b", output, re.MULTILINE)
    return _supported_major(int(match[1])) if match else 0


def detect_nuke_major(path: PurePath) -> int:
    """Find a Nuke major version in the executable name or its parents, or return 0."""
    names = (
        path.name.lower().removesuffix(".exe"),
        *(parent.name.lower().removesuffix(".app") for parent in path.parents),
    )
    for name in names:
        match = re.fullmatch(r"nuke([0-9]{2})(?:\.[0-9]+(?:v[0-9]+)?)?", name)
        if match and (major := _supported_major(int(match[1]))):
            return major
    return 0


class LaunchMode(enum.Enum):
    DIRECT = "direct"
    REZ = "rez"
    SHOTGRID_FLOW = "shotgrid_flow"
    CUSTOM = "custom"


@dataclasses.dataclass
class NukeInstallation:
    """A named Nuke installation entry from Engine Settings."""

    display_name: str
    executable_path: str
    launch_mode: LaunchMode = LaunchMode.DIRECT
    launch_args: str = ""
    env_overrides: dict[str, str] = dataclasses.field(default_factory=dict)
    notes: str = ""
    annotator_nuke_version: int = 16

    @property
    def uses_headless_wrapper(self) -> bool:
        return self.launch_mode is LaunchMode.REZ or (
            self.launch_mode is LaunchMode.CUSTOM and bool(self.launch_args.strip())
        )

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> NukeInstallation:
        display_name = d["display_name"]
        return cls(
            display_name=display_name,
            executable_path=_read_installation_string(d, display_name, "executable_path"),
            launch_mode=LaunchMode(d.get("launch_mode", "direct")),
            launch_args=_read_installation_string(d, display_name, "launch_args"),
            env_overrides=dict(d.get("env_overrides", {})),
            notes=d.get("notes", ""),
            annotator_nuke_version=int(d.get("annotator_nuke_version", 16)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "display_name": self.display_name,
            "executable_path": self.executable_path,
            "launch_mode": self.launch_mode.value,
            "launch_args": self.launch_args,
            "env_overrides": self.env_overrides,
            "notes": self.notes,
            "annotator_nuke_version": self.annotator_nuke_version,
        }


def validate_executable_path(executable_path: str) -> None:
    if not executable_path:
        raise ValueError(
            "Nuke executable is not configured for this direct launch. Set Nuke Executable (override) "
            "or configure an absolute executable path for the selected Nuke installation or nuke.executable."
        )
    path = Path(executable_path)
    if not path.is_absolute():
        raise ValueError(f"Nuke executable must be an absolute path: {executable_path}")
    if not path.is_file():
        raise FileNotFoundError(f"Nuke executable not found: {executable_path}")


@dataclasses.dataclass(frozen=True)
class HeadlessLaunch:
    prefix: tuple[str, ...]
    runner_script: str
    requires_local_executable: bool

    def validate(self) -> None:
        if self.requires_local_executable:
            validate_executable_path(self.prefix[0])

    def command(self, manifest_path: str, output_manifest_path: str) -> list[str]:
        return [
            *self.prefix,
            "-t",
            self.runner_script,
            "--manifest",
            manifest_path,
            "--output-manifest",
            output_manifest_path,
        ]


def _split_launch_args(arguments: str) -> list[str]:
    if sys.platform != "win32":
        return shlex.split(arguments)

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32")
    parse = shell.CommandLineToArgvW
    parse.argtypes = (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int))
    parse.restype = ctypes.POINTER(ctypes.c_wchar_p)
    free = kernel.LocalFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = ctypes.c_void_p

    count = ctypes.c_int()
    # Windows applies different quoting rules to argv[0]. Keep user tokens in the argument positions.
    argv = parse(f"launcher {arguments}", ctypes.pointer(count))
    if not argv:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return argv[1 : count.value]
    finally:
        free(argv)


def resolve_headless_launch(
    executable_path: str, runner_script: str, installation: NukeInstallation | None
) -> HeadlessLaunch:
    if (
        installation is None
        or installation.launch_mode is LaunchMode.DIRECT
        or (installation.launch_mode is LaunchMode.CUSTOM and not installation.uses_headless_wrapper)
    ):
        return HeadlessLaunch((executable_path,), runner_script, requires_local_executable=True)

    match installation.launch_mode:
        case LaunchMode.REZ:
            packages = installation.launch_args.strip() or "nuke"
            prefix = ("rez-env", *_split_launch_args(packages), "--", "nuke")
            return HeadlessLaunch(prefix, runner_script, requires_local_executable=False)
        case LaunchMode.CUSTOM:
            prefix = tuple(
                argument.replace("{display_name}", installation.display_name).replace("{script}", runner_script)
                for argument in _split_launch_args(installation.launch_args)
            )
            if not prefix or not prefix[0]:
                raise ValueError("Custom Nuke launch arguments must name a launcher")
            return HeadlessLaunch(prefix, runner_script, requires_local_executable=False)
        case LaunchMode.SHOTGRID_FLOW:
            raise NotImplementedError("ShotGrid/Flow launcher not yet implemented")
        case _:
            raise NotImplementedError(f"Unknown launch mode: {installation.launch_mode}")


def list_configured_installations(get_config_value: Callable[[str], Any]) -> list[NukeInstallation]:
    """Read nuke.installations from engine settings.

    Accepts either a list of dicts (each with a display_name key) or a dict keyed
    by display name. The list form is what the engine persists in the user config;
    the dict form is the library default that avoids the engine's set()-based list merge.
    """
    raw = get_config_value(_INSTALLATIONS_SETTING) or {}
    if isinstance(raw, list):
        return [NukeInstallation.from_dict(d) for d in raw]
    return [NukeInstallation.from_dict({"display_name": name, **data}) for name, data in raw.items()]


def auto_discover_installations() -> list[NukeInstallation]:
    """Return NukeInstallation entries from filesystem discovery."""
    from publish_gizmo.nuke_discovery import discover_nuke_executables

    installations: list[NukeInstallation] = []
    for exe_path in discover_nuke_executables():
        path = Path(exe_path)
        stem = path.stem or exe_path
        major = detect_nuke_major(path)
        installations.append(
            NukeInstallation(display_name=stem, executable_path=exe_path, annotator_nuke_version=major)
        )
    return installations


def _unconfigured_discoveries(configured: list[NukeInstallation]) -> list[NukeInstallation]:
    configured_paths = {os.path.realpath(inst.executable_path) for inst in configured if inst.executable_path}
    return [d for d in auto_discover_installations() if os.path.realpath(d.executable_path) not in configured_paths]


def merged_installations(get_config_value: Callable[[str], Any]) -> list[NukeInstallation]:
    """Return configured installations first, then auto-discovered ones not already listed."""
    configured = list_configured_installations(get_config_value)
    return [*configured, *_unconfigured_discoveries(configured)]


def find_installation(display_name: str, get_config_value: Callable[[str], Any]) -> NukeInstallation | None:
    """Find an installation by display name, checking configured names first."""
    configured = list_configured_installations(get_config_value)
    for installation in configured:
        if installation.display_name == display_name:
            return installation
    return next((inst for inst in _unconfigured_discoveries(configured) if inst.display_name == display_name), None)
