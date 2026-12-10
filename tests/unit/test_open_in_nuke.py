from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from execution.direct import sanitize_nuke_launch_env
from nuke_nodes.nuke_script_node import _build_open_in_nuke_launch
from nuke_runner.manifest import KnobOverride
from tests.unit.nuke_script_node_fakes import answer_config_requests, make_nuke_script_node


@pytest.fixture(autouse=True)
def version_output() -> Iterator[MagicMock]:
    with patch(
        "nuke_nodes.nuke_script_node.DirectSubprocessProvider.version_output", return_value="Nuke 15.1v3 64 bit\n"
    ) as probe:
        yield probe


@pytest.mark.parametrize(
    ("launch_mode", "override_path", "expected_major"),
    [
        pytest.param("direct", "Nuke16/Nuke17.0.exe", 15, id="override-beats-direct"),
        pytest.param("rez", "Nuke16/Nuke17.0.exe", 15, id="override-beats-rez"),
        pytest.param("custom", "Nuke16/Nuke17.0.exe", 15, id="override-beats-custom"),
        pytest.param("direct", None, 14, id="selected-direct"),
        pytest.param("rez", None, 14, id="selected-rez-opens-directly"),
        pytest.param("custom", None, 14, id="selected-custom-opens-directly"),
        pytest.param(None, None, 15, id="global-fallback"),
    ],
)
def test_open_in_nuke_uses_the_winning_executable_and_annotator_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch_mode: str | None,
    override_path: str | None,
    expected_major: int,
) -> None:
    script = tmp_path / "comp.nk"
    installation_exe = tmp_path / "Nuke16.0.exe"
    global_exe = tmp_path / "Nuke17.0.exe"
    for path in (script, installation_exe, global_exe):
        path.touch()
    override = tmp_path / override_path if override_path else None
    if override is not None:
        override.parent.mkdir()
        override.touch()
    annotator = tmp_path / "annotator"
    plugin = tmp_path / "plugins"
    inherited = tmp_path / "inherited"
    monkeypatch.setenv("NUKE_PATH", str(inherited))
    monkeypatch.setenv("foundry_LICENSE", "test-license")
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.delenv("NUKE_TEST_STUDIO_ONLY", raising=False)

    node = make_nuke_script_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "nuke_installation": "Studio Nuke" if launch_mode else "(none configured)",
        "nuke_executable": str(override) if override else "",
    }.get
    config = {
        "nuke.executable": str(global_exe),
        "nuke.env": {"NUKE_TEST_PROFILE": "global"},
        "nuke.nuke_path": [str(plugin)],
        "nuke.installations": {
            "Studio Nuke": {
                "executable_path": str(installation_exe),
                "annotator_nuke_version": 14,
                "launch_mode": launch_mode,
                "launch_args": "nuke-16" if launch_mode == "rez" else "studio-launch --nuke",
                "env_overrides": {"NUKE_TEST_PROFILE": "studio", "NUKE_TEST_STUDIO_ONLY": "enabled"},
            }
        }
        if launch_mode
        else {},
    }
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[]),
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=annotator) as get_plugin,
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)

        result = node._open_in_nuke(MagicMock(), MagicMock())

    assert result.success, result.details
    launch.assert_called_once()
    argv = launch.call_args.args[0]
    expected_exe = override or (installation_exe if launch_mode else global_exe)
    assert argv[:2] == [str(expected_exe), "-p"]
    assert len(argv) == 3
    get_plugin.assert_called_once_with(expected_major)
    env = launch.call_args.kwargs["env"]
    using_installation = launch_mode is not None and override is None
    assert env["NUKE_TEST_PROFILE"] == ("studio" if using_installation else "global")
    assert env.get("NUKE_TEST_STUDIO_ONLY") == ("enabled" if using_installation else None)
    assert env["foundry_LICENSE"] == "test-license"
    assert env["NUKE_PATH"].split(os.pathsep) == [annotator.as_posix(), str(plugin), str(inherited)]
    assert "QT_QPA_PLATFORM" not in env
    launch.return_value.wait.assert_not_called()
    launch.return_value.communicate.assert_not_called()


@pytest.mark.parametrize(
    ("installation", "probe_output", "expected_major", "probed"),
    [
        pytest.param(None, "Nuke 14.1v8 64 bit x86_64\n", 14, True, id="override-reported-version-beats-path"),
        pytest.param(None, "", None, True, id="override-unrecognised-output-is-an-error"),
        pytest.param(
            {"annotator_nuke_version": 0},
            "Nuke 17.0v1 64 bit x86_64\n",
            17,
            True,
            id="unknown-installation-version-uses-reported",
        ),
        pytest.param(
            {"annotator_nuke_version": 0}, "", None, True, id="unknown-installation-version-unreported-is-an-error"
        ),
        pytest.param(
            {"annotator_nuke_version": 14},
            "Nuke 17.0v1 64 bit x86_64\n",
            14,
            False,
            id="installation-version-is-not-probed",
        ),
    ],
)
def test_open_in_nuke_uses_the_version_the_executable_reports(
    tmp_path: Path,
    version_output: MagicMock,
    installation: dict[str, object] | None,
    probe_output: str,
    expected_major: int | None,
    probed: bool,
) -> None:
    script = tmp_path / "comp.nk"
    executable = tmp_path / "Nuke16.0" / "Nuke16.0.exe"
    executable.parent.mkdir()
    for path in (script, executable):
        path.touch()
    version_output.return_value = probe_output
    node = make_nuke_script_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "nuke_installation": "Studio" if installation else "",
        "nuke_executable": "" if installation else str(executable),
    }.get
    installations = {"Studio": {**installation, "executable_path": str(executable)}} if installation is not None else {}
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[]),
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path) as get_plugin,
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests({"nuke.installations": installations})

        result = node._open_in_nuke(MagicMock(), MagicMock())

    if probed:
        version_output.assert_called_once()
        assert version_output.call_args.args[0] == str(executable)
    else:
        version_output.assert_not_called()
    if expected_major is None:
        assert not result.success
        assert f"`{executable} --version`" in result.details
        launch.assert_not_called()
        get_plugin.assert_not_called()
    else:
        assert result.success, result.details
        get_plugin.assert_called_once_with(expected_major)


def test_open_in_nuke_reports_a_missing_override_with_valid_fallbacks(tmp_path: Path) -> None:
    script, selected, fallback = (tmp_path / name for name in ("comp.nk", "selected.exe", "fallback.exe"))
    for path in (script, selected, fallback):
        path.touch()
    missing = tmp_path / "missing.exe"
    node = make_nuke_script_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "nuke_installation": "Studio Nuke",
        "nuke_executable": str(missing),
    }.get
    config = {
        "nuke.executable": str(fallback),
        "nuke.installations": {"Studio Nuke": {"executable_path": str(selected)}},
    }
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[]),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)

        result = node._open_in_nuke(MagicMock(), MagicMock())

    assert not result.success
    assert result.details == f"Nuke executable not found: {missing}"
    launch.assert_not_called()


@pytest.mark.parametrize(("mode", "arguments"), [("rez", ""), ("custom", "studio-launch --nuke")])
def test_open_in_nuke_keeps_wrapper_environment_and_uses_the_fallback_executable_version(
    tmp_path: Path, version_output: MagicMock, mode: str, arguments: str
) -> None:
    script = tmp_path / "comp.nk"
    fallback = tmp_path / "Nuke16.0.exe"
    version_output.return_value = "Nuke 17.0v1 64 bit x86_64\n"
    script.touch()
    fallback.touch()
    node = make_nuke_script_node()
    node.get_parameter_value.side_effect = {"script_path": str(script), "nuke_installation": "Studio"}.get
    config = {
        "nuke.executable": str(fallback),
        "nuke.env": {"NUKE_TEST_PROFILE": "global", "NUKE_TEST_GLOBAL_ONLY": "enabled"},
        "nuke.installations": {
            "Studio": {
                "launch_mode": mode,
                "launch_args": arguments,
                "annotator_nuke_version": 16,
                "env_overrides": {"NUKE_TEST_PROFILE": "studio", "NUKE_TEST_STUDIO_ONLY": "enabled"},
            }
        },
    }
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path) as get_plugin,
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)

        result = node._open_in_nuke(MagicMock(), MagicMock())

    assert result.success, result.details
    launch.assert_called_once()
    assert launch.call_args.args[0][:2] == [str(fallback), "-p"]
    assert version_output.call_args.args[0] == str(fallback)
    get_plugin.assert_called_once_with(17)
    env = launch.call_args.kwargs["env"]
    assert env["NUKE_TEST_PROFILE"] == "studio"
    assert env["NUKE_TEST_STUDIO_ONLY"] == "enabled"
    assert env["NUKE_TEST_GLOBAL_ONLY"] == "enabled"


@pytest.mark.parametrize("selected", ["Studio", ""], ids=["wrapper-fallback", "global"])
def test_open_in_nuke_reports_an_error_when_the_fallback_executable_reports_no_version(
    tmp_path: Path, version_output: MagicMock, selected: str
) -> None:
    script = tmp_path / "comp.nk"
    fallback = tmp_path / "Nuke16.0.exe"
    for path in (script, fallback):
        path.touch()
    version_output.return_value = ""
    node = make_nuke_script_node()
    node.get_parameter_value.side_effect = {"script_path": str(script), "nuke_installation": selected}.get
    config = {
        "nuke.executable": str(fallback),
        "nuke.installations": {"Studio": {"launch_mode": "rez", "annotator_nuke_version": 16}},
    }
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[]),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)

        result = node._open_in_nuke(MagicMock(), MagicMock())

    assert not result.success
    assert f"`{fallback} --version`" in result.details
    launch.assert_not_called()


def test_open_in_nuke_requires_a_global_executable_when_the_selected_wrapper_has_none(tmp_path: Path) -> None:
    script = tmp_path / "comp.nk"
    script.touch()
    node = make_nuke_script_node()
    node.get_parameter_value.side_effect = {"script_path": str(script), "nuke_installation": "Studio"}.get
    config = {"nuke.installations": {"Studio": {"launch_mode": "rez"}}}

    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)
        result = node._open_in_nuke(MagicMock(), MagicMock())

    assert not result.success
    assert "Nuke executable is not configured for this direct launch" in result.details
    launch.assert_not_called()


@pytest.mark.parametrize("source", ["override", "global", "selected-rez"])
def test_open_in_nuke_rejects_relative_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    script = tmp_path / "comp.nk"
    fallback = tmp_path / "Nuke.exe"
    script.touch()
    fallback.touch()
    monkeypatch.chdir(tmp_path)
    node = make_nuke_script_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "nuke_installation": "Studio" if source == "selected-rez" else "",
        "nuke_executable": "Nuke.exe" if source == "override" else "",
    }.get
    config = {
        "nuke.executable": "Nuke.exe" if source == "global" else str(fallback),
        "nuke.installations": {"Studio": {"executable_path": "Nuke.exe", "launch_mode": "rez"}},
    }
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[]),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)

        result = node._open_in_nuke(MagicMock(), MagicMock())

    assert not result.success
    assert "absolute path" in result.details
    assert "Nuke.exe" in result.details
    launch.assert_not_called()


def test_command_does_not_use_t_flag() -> None:
    cmd = _build_open_in_nuke_launch("/usr/bin/nuke", "/comp/shot.nk", [])
    assert "-t" not in cmd


def test_command_includes_p_flag_and_startup_script() -> None:
    cmd = _build_open_in_nuke_launch("/usr/bin/nuke", "/comp/shot.nk", [])
    assert cmd[0] == "/usr/bin/nuke"
    assert "-p" in cmd
    p_idx = cmd.index("-p")
    startup = cmd[p_idx + 1]
    assert startup.endswith(".py")
    assert os.path.exists(startup)
    # .nk path must NOT be a CLI arg — it is baked into the startup script body
    assert "/comp/shot.nk" not in cmd


def test_startup_script_calls_script_open() -> None:
    cmd = _build_open_in_nuke_launch("/usr/bin/nuke", "/comp/shot.nk", [])
    startup_path = cmd[cmd.index("-p") + 1]
    with open(startup_path, encoding="utf-8") as f:
        src = f.read()
    assert "nuke.scriptOpen(" in src
    assert "/comp/shot.nk" in src


def test_startup_script_contains_manifest_path() -> None:
    cmd = _build_open_in_nuke_launch("/usr/bin/nuke", "/comp/shot.nk", [])
    startup_path = cmd[cmd.index("-p") + 1]
    with open(startup_path, encoding="utf-8") as f:
        src = f.read()
    # The manifest path must appear as a Python string literal in the startup script
    assert "open(" in src
    assert ".json" in src


def test_overrides_serialised_to_manifest() -> None:
    overrides = [
        KnobOverride(node="Grade1", knob="gain", value=1.4),
        KnobOverride(node="Grade1", knob="gamma", value=0.9),
    ]
    cmd = _build_open_in_nuke_launch("/usr/bin/nuke", "/comp/shot.nk", overrides)

    # Find the manifest file path from the startup script source
    startup_path = cmd[cmd.index("-p") + 1]
    with open(startup_path, encoding="utf-8") as f:
        src = f.read()
    # Extract the quoted path from the open() call in the startup script
    import re

    match = re.search(r"open\((['\"][^'\"]+['\"])", src)
    assert match, "could not find open() path in startup script"
    manifest_path = match.group(1).strip("'\"")

    with open(manifest_path, encoding="utf-8") as f:
        data = json.load(f)
    assert data["knob_overrides"] == [
        {"node": "Grade1", "knob": "gain", "value": 1.4},
        {"node": "Grade1", "knob": "gamma", "value": 0.9},
    ]


def test_empty_overrides_produces_empty_array() -> None:
    cmd = _build_open_in_nuke_launch("/usr/bin/nuke", "/comp/shot.nk", [])
    startup_path = cmd[cmd.index("-p") + 1]
    with open(startup_path, encoding="utf-8") as f:
        src = f.read()
    import re

    match = re.search(r"open\((['\"][^'\"]+['\"])", src)
    assert match
    manifest_path = match.group(1).strip("'\"")
    with open(manifest_path, encoding="utf-8") as f:
        data = json.load(f)
    assert data["knob_overrides"] == []


class TestSanitizeNukeLaunchEnv:
    """The Nuke launch env must not shadow Nuke's own Qt plugins or interpreter."""

    def test_strips_engine_python_vars(self) -> None:
        base = {
            "PYTHONPATH": "/opt/venvs/engine/lib/python3.12/site-packages",
            "PYTHONHOME": "/opt/py312",
            "PYTHONEXECUTABLE": "/opt/venvs/engine/bin/python",
            "VIRTUAL_ENV": "/opt/venvs/engine",
        }
        env = sanitize_nuke_launch_env(base, {})
        for key in base:
            assert key not in env

    def test_strips_qt_plugin_paths(self) -> None:
        base = {"QT_PLUGIN_PATH": "/opt/venvs/engine/lib/cv2/plugins", "QT_QPA_PLATFORM_PLUGIN_PATH": "/opt/plugins"}
        env = sanitize_nuke_launch_env(base, {})
        for key in base:
            assert key not in env

    def test_preserves_unrelated_vars(self) -> None:
        base = {"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/opt/nuke/lib", "foundry_LICENSE": "set-by-secrets-panel"}
        env = sanitize_nuke_launch_env(base, {})
        for key, value in base.items():
            assert env[key] == value

    def test_overrides_win_over_the_strip(self) -> None:
        """The ordering guarantee: an installation can deliberately reinstate a stripped var."""
        env = sanitize_nuke_launch_env({"PYTHONPATH": "/leaked"}, {"PYTHONPATH": "/deliberate/site-packages"})
        assert env["PYTHONPATH"] == "/deliberate/site-packages"

    def test_does_not_mutate_base_env(self) -> None:
        base = {"PYTHONPATH": "/leaked", "PATH": "/usr/bin"}
        original = dict(base)
        sanitize_nuke_launch_env(base, {"HOME": "/home/user"})
        assert base == original
