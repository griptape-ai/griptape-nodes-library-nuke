from __future__ import annotations

import dataclasses
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from griptape_nodes.utils.dict_utils import drop_blank_values

from execution.installations import (
    LaunchMode,
    NukeInstallation,
    auto_discover_installations,
    detect_nuke_major,
    find_installation,
    merged_installations,
    parse_nuke_version_output,
    resolve_headless_launch,
)


def _inst(**kwargs) -> NukeInstallation:
    defaults = {"display_name": "Nuke16", "executable_path": "/opt/nuke16/nuke"}
    return NukeInstallation(**{**defaults, **kwargs})


def test_launch_mode_values():
    assert LaunchMode.DIRECT.value == "direct"
    assert LaunchMode.REZ.value == "rez"
    assert LaunchMode.SHOTGRID_FLOW.value == "shotgrid_flow"
    assert LaunchMode.CUSTOM.value == "custom"


def test_nuke_installation_roundtrips_to_dict():
    inst = NukeInstallation(
        display_name="Nuke 16.0v3",
        executable_path="/opt/nuke/nuke16",
        launch_mode=LaunchMode.REZ,
        launch_args="nuke-16 ocio-2",
        env_overrides={"OCIO": "/studio/ocio/config.ocio"},
        notes="Studio standard",
    )
    assert NukeInstallation.from_dict(inst.to_dict()) == inst


def test_direct_launch_places_runner_and_manifest_arguments_after_executable() -> None:
    installation = _inst(launch_mode=LaunchMode.DIRECT)
    launch = resolve_headless_launch(installation.executable_path, "runner.py", installation)
    cmd = launch.command("in.json", "out.json")
    assert cmd == ["/opt/nuke16/nuke", "-t", "runner.py", "--manifest", "in.json", "--output-manifest", "out.json"]


def test_rez_launch_includes_packages_and_runner_arguments():
    inst = _inst(launch_mode=LaunchMode.REZ, launch_args="nuke-16 ocio-2.4")
    launch = resolve_headless_launch(inst.executable_path, "runner.py", inst)
    cmd = launch.command("in.json", "out.json")
    assert cmd == [
        "rez-env",
        "nuke-16",
        "ocio-2.4",
        "--",
        "nuke",
        "-t",
        "runner.py",
        "--manifest",
        "in.json",
        "--output-manifest",
        "out.json",
    ]


def test_custom_launch_substitutes_tokens():
    inst = _inst(
        display_name="Nuke16",
        launch_mode=LaunchMode.CUSTOM,
        launch_args="/studio/launch.sh --version {display_name} --script {script}",
    )
    launch = resolve_headless_launch(inst.executable_path, "runner.py", inst)
    cmd = launch.command("in.json", "out.json")
    assert cmd[:5] == ["/studio/launch.sh", "--version", "Nuke16", "--script", "runner.py"]
    assert "--manifest" in cmd
    assert "--output-manifest" in cmd


@pytest.mark.parametrize("shape", ["keyed", "list"])
@pytest.mark.parametrize(
    ("field", "repair"),
    [
        ("launch_args", '"launch_args": "nuke-16"'),
        ("executable_path", '"executable_path": "/opt/Nuke16.0/Nuke16.0"'),
    ],
)
@pytest.mark.parametrize(
    ("value", "actual_type"),
    [(False, "a boolean"), (0, "a number"), (["private-value"], "an array"), ({}, "an object")],
)
def test_installation_reports_invalid_field_type_without_showing_the_value(
    shape: str, field: str, repair: str, value: Any, actual_type: str
) -> None:
    entry = {"launch_mode": "custom", field: value}
    installations = {"Studio Nuke": entry} if shape == "keyed" else [{"display_name": "Studio Nuke", **entry}]

    with pytest.raises(ValueError) as error:
        find_installation("Studio Nuke", lambda _: installations)

    message = str(error.value)
    assert f"Nuke installation 'Studio Nuke' in nuke.installations: {field} must be a JSON string" in message
    assert f"found {actual_type}" in message
    assert "griptape_nodes_config.json" in message
    assert repair in message
    assert "Restart the engine, then click Refresh UI." in message
    assert "private-value" not in message


@pytest.mark.parametrize("shape", ["keyed", "list"])
@pytest.mark.parametrize(
    "path_setting", [{}, {"executable_path": ""}, {"executable_path": None}], ids=["omitted", "blank", "null"]
)
@pytest.mark.parametrize(("mode", "arguments"), [("rez", "nuke-16"), ("custom", "studio-nuke")])
def test_wrapper_only_installations_load_after_engine_normalisation(
    shape: str, path_setting: dict[str, str | None], mode: str, arguments: str
) -> None:
    entry = {"launch_mode": mode, "launch_args": arguments, **path_setting}
    installations = {"Studio": entry} if shape == "keyed" else [{"display_name": "Studio", **entry}]
    config = drop_blank_values({"nuke": {"installations": installations}})

    installation = find_installation("Studio", lambda _: config["nuke"]["installations"])

    assert installation is not None
    assert installation.executable_path == ""
    launch = resolve_headless_launch(installation.executable_path, "runner.py", installation)
    launch.validate()


@pytest.mark.parametrize("mode", ["direct", "custom"])
def test_installation_without_a_wrapper_requires_a_direct_path(mode: str) -> None:
    installation = NukeInstallation.from_dict({"display_name": "Studio", "launch_mode": mode})
    launch = resolve_headless_launch(installation.executable_path, "runner.py", installation)

    with pytest.raises(ValueError, match="Nuke executable is not configured for this direct launch"):
        launch.validate()


def test_custom_placeholders_preserve_spaces_and_windows_path_separators() -> None:
    runner = r"C:\Program Files\Griptape Nodes\runner.py"
    installation = _inst(
        display_name="Studio Nuke 17",
        launch_mode=LaunchMode.CUSTOM,
        launch_args=r'"C:\Program Files\Studio\launch.exe" --name {display_name} --runner "{script}"',
    )

    launch = resolve_headless_launch(installation.executable_path, runner, installation)

    assert launch.prefix == (r"C:\Program Files\Studio\launch.exe", "--name", "Studio Nuke 17", "--runner", runner)


@pytest.mark.skipif(sys.platform != "win32", reason="uses the Windows command-line parser")
def test_windows_custom_launch_preserves_unc_paths_and_a_quoted_trailing_backslash() -> None:
    installation = _inst(
        launch_mode=LaunchMode.CUSTOM,
        launch_args=r'"\\server\share\Studio Tools\launch.exe" --directory "C:\Program Files\Nuke\\" --empty ""',
    )

    launch = resolve_headless_launch(installation.executable_path, "runner.py", installation)

    assert launch.prefix == (
        r"\\server\share\Studio Tools\launch.exe",
        "--directory",
        "C:\\Program Files\\Nuke\\",
        "--empty",
        "",
    )


@pytest.mark.parametrize("mode", [LaunchMode.CUSTOM, LaunchMode.REZ])
def test_windows_launch_passes_quoted_arguments_to_the_native_parser(mode: LaunchMode) -> None:
    arguments = r'"\\server\share\Studio Tools\launch.exe" --name {display_name}'
    installation = _inst(launch_mode=mode, launch_args=arguments)
    native_args = ["placeholder", r"\\server\share\Studio Tools\launch.exe", "--name", "{display_name}"]
    with (
        patch.object(sys, "platform", "win32"),
        patch("ctypes.WinDLL", create=True) as load_library,
    ):
        shell = MagicMock()
        kernel = MagicMock()
        load_library.side_effect = [shell, kernel]

        def parse_windows_command_line(command: str, argument_count: Any) -> list[str]:
            assert command.partition(" ")[2] == arguments
            argument_count.contents.value = len(native_args)
            return native_args

        shell.CommandLineToArgvW.side_effect = parse_windows_command_line

        launch = resolve_headless_launch(installation.executable_path, "runner.py", installation)

    shell.CommandLineToArgvW.assert_called_once()
    kernel.LocalFree.assert_called_once_with(native_args)
    if mode is LaunchMode.CUSTOM:
        assert launch.prefix == (native_args[1], "--name", installation.display_name)
    else:
        assert launch.prefix == ("rez-env", *native_args[1:], "--", "nuke")


def test_posix_custom_launch_keeps_shell_style_quoting() -> None:
    installation = _inst(launch_mode=LaunchMode.CUSTOM, launch_args=r"'/studio/Launch Tool' --name Studio\ Nuke")

    with patch.object(sys, "platform", "linux"):
        launch = resolve_headless_launch(installation.executable_path, "runner.py", installation)

    assert launch.prefix == ("/studio/Launch Tool", "--name", "Studio Nuke")


@pytest.mark.parametrize("launch_args", ["", "   "])
def test_custom_without_a_command_keeps_the_executable_as_one_argument(launch_args: str) -> None:
    executable = r"C:\Program Files\Nuke17.0v1\Nuke17.0.exe"
    inst = _inst(launch_mode=LaunchMode.CUSTOM, executable_path=executable, launch_args=launch_args)

    launch = resolve_headless_launch(executable, "runner.py", inst)
    cmd = launch.command("in.json", "out.json")

    assert cmd == [executable, "-t", "runner.py", "--manifest", "in.json", "--output-manifest", "out.json"]


@pytest.mark.parametrize("settings", [{}, {"launch_args": None}, {"launch_args": ""}, {"launch_args": "   "}])
@pytest.mark.parametrize("mode", [LaunchMode.CUSTOM, LaunchMode.REZ])
def test_blank_launch_arguments_use_the_mode_default(settings: dict[str, str | None], mode: LaunchMode) -> None:
    installation = NukeInstallation.from_dict(
        {"display_name": "Studio", "executable_path": "/opt/Nuke 16/Nuke16", "launch_mode": mode.value, **settings}
    )

    launch = resolve_headless_launch(installation.executable_path, "runner.py", installation)

    expected_prefix = ("rez-env", "nuke", "--", "nuke") if mode is LaunchMode.REZ else (installation.executable_path,)
    assert launch.prefix == expected_prefix


def test_shotgrid_launch_is_unsupported():
    inst = _inst(launch_mode=LaunchMode.SHOTGRID_FLOW)
    with pytest.raises(NotImplementedError, match="ShotGrid"):
        resolve_headless_launch(inst.executable_path, "runner.py", inst)


def test_unknown_launch_mode_is_unsupported():
    inst = _inst()
    inst = dataclasses.replace(inst, launch_mode=object())  # type: ignore[arg-type]
    with pytest.raises(NotImplementedError):
        resolve_headless_launch(inst.executable_path, "runner.py", inst)


def test_merged_installations_deduplicates_by_path():
    configured = [_inst(display_name="My Nuke 16", executable_path="/opt/nuke16")]
    discovered = [_inst(display_name="nuke16", executable_path="/opt/nuke16")]  # same path

    cfg_mock = MagicMock()
    cfg_mock.get_config_value.return_value = {"My Nuke 16": configured[0].to_dict()}

    with patch("execution.installations.auto_discover_installations", return_value=discovered):
        result = merged_installations(cfg_mock.get_config_value)

    assert len(result) == 1
    assert result[0].display_name == "My Nuke 16"


def test_find_installation_prefers_configured_name_without_discovery(tmp_path: Path) -> None:
    configured = _inst(executable_path=str(tmp_path / "configured"))
    discovered = _inst(executable_path=str(tmp_path / "discovered"))
    config = MagicMock()
    config.get_config_value.return_value = [configured.to_dict()]

    with patch("execution.installations.auto_discover_installations", return_value=[discovered]) as discover:
        result = find_installation(configured.display_name, config.get_config_value)

    assert result == configured
    discover.assert_not_called()


def test_find_installation_checks_discovered_names_after_applying_path_deduplication(tmp_path: Path) -> None:
    configured = _inst(display_name="Studio", executable_path=str(tmp_path / "configured"))
    duplicate = _inst(display_name="Duplicate", executable_path=configured.executable_path)
    discovered = _inst(display_name="Other Nuke", executable_path=str(tmp_path / "discovered"))
    config = MagicMock()
    config.get_config_value.return_value = [configured.to_dict()]

    with patch("execution.installations.auto_discover_installations", return_value=[duplicate, discovered]):
        found = find_installation(discovered.display_name, config.get_config_value)
        skipped = find_installation(duplicate.display_name, config.get_config_value)

    assert found == discovered
    assert skipped is None


def test_find_installation_returns_none_on_miss():
    cfg_mock = MagicMock()
    cfg_mock.get_config_value.return_value = {}
    with patch("execution.installations.auto_discover_installations", return_value=[]):
        result = find_installation("does-not-exist", cfg_mock.get_config_value)
    assert result is None


def test_auto_discover_installations_wraps_discovery():
    with patch(
        "publish_gizmo.nuke_discovery.discover_nuke_executables",
        return_value=["/opt/Nuke16.0v3/nuke16", "/opt/Nuke15.0/nuke15"],
    ):
        result = auto_discover_installations()
    assert len(result) == 2
    assert result[0].display_name == "nuke16"
    assert result[0].executable_path == "/opt/Nuke16.0v3/nuke16"
    assert result[0].launch_mode == LaunchMode.DIRECT


@pytest.mark.parametrize(
    ("path", "major"),
    [("/opt/NUKE15/Nuke17.0", 17), ("/opt/NUKE15/bin/nuke", 15)],
    ids=["executable-wins", "versioned-parent"],
)
def test_auto_discover_parses_annotator_version_from_path(path: str, major: int) -> None:
    with patch("publish_gizmo.nuke_discovery.discover_nuke_executables", return_value=[path]):
        result = auto_discover_installations()

    assert result[0].annotator_nuke_version == major


@pytest.mark.parametrize(
    ("path", "major"),
    [
        pytest.param(PurePosixPath("/mnt/nuke2024_share/bin/nuke"), 0, id="year-in-share-name"),
        pytest.param(PurePosixPath("/mnt/nuke17_share/bin/nuke"), 0, id="major-in-share-name"),
        pytest.param(PurePosixPath("/opt/Nuke2024/bin/nuke"), 0, id="out-of-range-name"),
        pytest.param(PurePosixPath("/opt/Nuke9/bin/nuke"), 0, id="below-range"),
        pytest.param(PurePosixPath("/opt/Nuke10/bin/nuke"), 10, id="lower-bound"),
        pytest.param(PurePosixPath("/opt/Nuke30/bin/nuke"), 30, id="upper-bound"),
        pytest.param(PurePosixPath("/opt/Nuke31/bin/nuke"), 0, id="above-range"),
        pytest.param(PurePosixPath("/opt/Nuke16.0v7/Nuke2024/bin/nuke"), 16, id="skip-rejected-parent"),
        pytest.param(PurePosixPath("/opt/Nuke16.0v7/Nuke15.1/bin/nuke"), 15, id="nearest-valid-parent"),
        pytest.param(PurePosixPath("/Applications/Nuke16.0v7.app/Contents/MacOS/Nuke"), 16, id="macos-bundle"),
        pytest.param(PureWindowsPath(r"C:\Program Files\Nuke15.1v3\NUKE17.0.EXE"), 17, id="windows-executable-wins"),
        pytest.param(PurePosixPath("/opt/Nuke17.exe/bin/nuke"), 0, id="exe-suffix-on-parent"),
        pytest.param(PurePosixPath("/opt/Nuke17.app"), 0, id="app-suffix-on-executable"),
    ],
)
def test_detect_nuke_major_recognises_only_versioned_nuke_names(
    path: PurePosixPath | PureWindowsPath, major: int
) -> None:
    assert detect_nuke_major(path) == major


def test_nuke_installation_roundtrip_includes_annotator_version():
    inst = _inst(annotator_nuke_version=15)
    assert NukeInstallation.from_dict(inst.to_dict()).annotator_nuke_version == 15


@pytest.mark.parametrize(
    ("output", "major"),
    [
        pytest.param(
            "Nuke 17.0v1 64 bit x86_64 (build: Feb 18 2026; revision: 465648)\n"
            "Nuke17.0 Copyright (c) 2026 The Foundry Visionmongers Ltd. All Rights Reserved.\n",
            17,
            id="nuke-17",
        ),
        pytest.param(
            "Nuke 16.0v4 64 bit x86_64 (build: Jun 12 2025; revision: 332282)\n"
            "Nuke16.0 Copyright (c) 2025 The Foundry Visionmongers Ltd. All Rights Reserved.\n",
            16,
            id="nuke-16",
        ),
        pytest.param(
            "Nuke 14.1v8 64 bit x86_64 (build: May 20 2025; revision: 321653)\n"
            "Nuke14.1 Copyright (c) 2025 The Foundry Visionmongers Ltd. All Rights Reserved.\n",
            14,
            id="nuke-14",
        ),
        pytest.param("studio launcher 2.3\nNuke 15.1v3 64 bit x86_64\n", 15, id="after-launcher-banner"),
        pytest.param("Nuke 9.0v8 64 bit\n", 0, id="below-range"),
        pytest.param("Nuke 31.0v1 64 bit\n", 0, id="above-range"),
        pytest.param("Nuke17.0 Copyright (c) 2026\n", 0, id="copyright-line-only"),
        pytest.param("usage: launcher [--version VERSION]\n", 0, id="unrecognised"),
        pytest.param("", 0, id="empty"),
    ],
)
def test_parse_nuke_version_output_reads_the_major_from_the_version_line(output: str, major: int) -> None:
    assert parse_nuke_version_output(output) == major
