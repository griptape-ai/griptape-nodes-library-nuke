from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from griptape_nodes.exe_types.param_types.parameter_button import ParameterButton
from griptape_nodes.retained_mode.engine import engine_scope

from execution.direct import NukeVersionProbeError, sanitize_nuke_launch_env
from nuke_nodes import nuke_script_node
from nuke_nodes.nuke_script_node import _build_open_in_nuke_launch
from nuke_runner.manifest import KnobOverride
from tests.unit.nuke_script_node_fakes import answer_config_requests, click_open_in_nuke, make_nuke_script_node


@pytest.fixture(autouse=True)
def _no_cached_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nuke_script_node, "_version_probes", nuke_script_node._VersionProbes())


@pytest.fixture(autouse=True)
def version_output() -> Iterator[MagicMock]:
    with patch(
        "nuke_nodes.nuke_script_node.DirectSubprocessProvider.version_output", return_value="Nuke 15.1v3 64 bit\n"
    ) as probe:
        yield probe


@pytest.mark.parametrize(
    ("launch_mode", "override_path"),
    [
        pytest.param("direct", "Nuke16/Nuke17.0.exe", id="override-beats-direct"),
        pytest.param("rez", "Nuke16/Nuke17.0.exe", id="override-beats-rez"),
        pytest.param("custom", "Nuke16/Nuke17.0.exe", id="override-beats-custom"),
        pytest.param("direct", None, id="selected-direct"),
        pytest.param("rez", None, id="selected-rez-opens-directly"),
        pytest.param("custom", None, id="selected-custom-opens-directly"),
        pytest.param(None, None, id="global-fallback"),
    ],
)
def test_open_in_nuke_uses_the_winning_executable_and_annotator_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version_output: MagicMock,
    launch_mode: str | None,
    override_path: str | None,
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

        result = click_open_in_nuke(node)

    assert result.success, result.details
    launch.assert_called_once()
    argv = launch.call_args.args[0]
    expected_exe = override or (installation_exe if launch_mode else global_exe)
    assert argv[:2] == [str(expected_exe), "-p"]
    assert len(argv) == 3
    assert version_output.call_args.args[0] == str(expected_exe)
    get_plugin.assert_called_once_with(15)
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
    ("installation", "probe_output", "expected_major"),
    [
        pytest.param(None, "Nuke 14.1v8 64 bit x86_64\n", 14, id="override-reported-version-beats-path"),
        pytest.param(None, "", None, id="override-unrecognised-output-is-an-error"),
        pytest.param({"launch_mode": "direct"}, "Nuke 17.0v1 64 bit x86_64\n", 17, id="installation-uses-reported"),
        pytest.param({"launch_mode": "direct"}, "", None, id="installation-unrecognised-output-is-an-error"),
        pytest.param(
            {"annotator_nuke_version": 14},
            "Nuke 17.0v1 64 bit x86_64\n",
            17,
            id="installation-annotator-version-key-is-ignored",
        ),
    ],
)
def test_open_in_nuke_uses_the_version_the_executable_reports(
    tmp_path: Path,
    version_output: MagicMock,
    installation: dict[str, object] | None,
    probe_output: str,
    expected_major: int | None,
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

        result = click_open_in_nuke(node)

    version_output.assert_called_once()
    assert version_output.call_args.args[0] == str(executable)
    assert result.success, result.details
    if expected_major is None:
        assert f"`{executable} --version`" in node._open_in_nuke_error.value
        assert not node._open_in_nuke_error.hide
        launch.assert_not_called()
        get_plugin.assert_not_called()
    else:
        assert node._open_in_nuke_error.hide
        get_plugin.assert_called_once_with(expected_major)


def _open_in_nuke_node(tmp_path: Path) -> tuple[Any, Path]:
    script = tmp_path / "comp.nk"
    executable = tmp_path / "Nuke"
    for path in (script, executable):
        path.touch()
    node = make_nuke_script_node()
    node.get_parameter_value.side_effect = {"script_path": str(script), "nuke_executable": str(executable)}.get
    return node, executable


def test_open_in_nuke_reuses_the_version_until_the_executable_changes(
    tmp_path: Path, version_output: MagicMock
) -> None:
    node, executable = _open_in_nuke_node(tmp_path)
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path) as get_plugin,
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests({})

        click_open_in_nuke(node)
        node._version_probe = None
        cached = node._open_in_nuke(MagicMock(), MagicMock())
        assert node._version_probe is None
        assert launch.call_count == 2
        assert version_output.call_count == 1

        stat = executable.stat()
        os.utime(executable, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        version_output.return_value = "Nuke 17.0v1 64 bit\n"
        click_open_in_nuke(node)

    assert cached.success, cached.details
    assert "Nuke is open" in cached.details
    assert version_output.call_count == 2
    assert launch.call_count == 3
    assert [c.args[0] for c in get_plugin.call_args_list] == [15, 15, 17]


def test_open_in_nuke_does_not_retry_a_version_it_could_not_read(tmp_path: Path, version_output: MagicMock) -> None:
    node, _ = _open_in_nuke_node(tmp_path)
    version_output.return_value = ""
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        click_open_in_nuke(node)
        version_output.return_value = "Nuke 15.1v3 64 bit\n"
        with patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path):
            click_open_in_nuke(node)

    assert version_output.call_count == 2
    launch.assert_called_once()
    assert node._open_in_nuke_error.hide


def test_open_in_nuke_returns_before_the_version_probe_finishes(tmp_path: Path, version_output: MagicMock) -> None:
    node, _ = _open_in_nuke_node(tmp_path)
    answer = threading.Event()
    version_output.side_effect = lambda *_: answer.wait(5) and "Nuke 15.1v3 64 bit\n"
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests({})

        first = node._open_in_nuke(MagicMock(), MagicMock())
        second = node._open_in_nuke(MagicMock(), MagicMock())
        launch.assert_not_called()
        answer.set()
        node._version_probe.join()

    assert first.success, first.details
    assert not second.success
    assert "still asking Nuke for its version" in second.details
    version_output.assert_called_once()
    launch.assert_called_once()


async def test_open_in_nuke_shows_a_probe_error_from_the_engine_loop(tmp_path: Path, version_output: MagicMock) -> None:
    node, executable = _open_in_nuke_node(tmp_path)
    version_output.return_value = ""
    loop = asyncio.get_running_loop()
    shown = asyncio.Event()
    emitted_on: list[int] = []

    def emit() -> None:
        emitted_on.append(threading.get_ident())
        shown.set()

    node.emit_parameter_changes.side_effect = emit
    with patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine:
        engine.handle_request.side_effect = answer_config_requests({})
        node._open_in_nuke(MagicMock(), MagicMock())
        await asyncio.wait_for(shown.wait(), 5)

    assert loop.is_running()
    assert emitted_on == [threading.get_ident()]
    assert f"`{executable} --version`" in node._open_in_nuke_error.value
    assert not node._open_in_nuke_error.hide


def test_open_in_nuke_shows_an_error_the_probe_thread_raises(tmp_path: Path, version_output: MagicMock) -> None:
    node, _ = _open_in_nuke_node(tmp_path)
    version_output.side_effect = UnicodeEncodeError("utf-8", "", 0, 1, "surrogates not allowed")
    with patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine:
        engine.handle_request.side_effect = answer_config_requests({})
        result = click_open_in_nuke(node)

    assert result.success, result.details
    assert "Open in Nuke failed: " in node._open_in_nuke_error.value
    assert "surrogates not allowed" in node._open_in_nuke_error.value


def test_refresh_ui_forgets_probed_versions(tmp_path: Path, version_output: MagicMock) -> None:
    node, _ = _open_in_nuke_node(tmp_path)
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path),
        patch("execution.direct.subprocess.Popen"),
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        click_open_in_nuke(node)
        with (
            patch.object(node, "_refresh_installation_choices"),
            patch.object(node, "_existing_script_path", return_value=None),
        ):
            node._on_refresh_ui(MagicMock(), MagicMock())
        click_open_in_nuke(node)

    assert version_output.call_count == 2


def test_refresh_ui_during_a_probe_discards_its_version(tmp_path: Path, version_output: MagicMock) -> None:
    node, _ = _open_in_nuke_node(tmp_path)
    answer = threading.Event()
    version_output.side_effect = lambda *_: answer.wait(5) and "Nuke 15.1v3 64 bit\n"
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path),
        patch("execution.direct.subprocess.Popen"),
        patch.object(node, "_refresh_installation_choices"),
        patch.object(node, "_existing_script_path", return_value=None),
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        node._open_in_nuke(MagicMock(), MagicMock())
        node._on_refresh_ui(MagicMock(), MagicMock())
        answer.set()
        node._version_probe.join()
        click_open_in_nuke(node)

    assert version_output.call_count == 2


def test_open_in_nuke_probes_each_name_a_launcher_is_invoked_by(tmp_path: Path, version_output: MagicMock) -> None:
    launcher = tmp_path / "launcher"
    launcher.touch()
    script = tmp_path / "comp.nk"
    script.touch()
    aliases = [tmp_path / "nuke15", tmp_path / "nuke17"]
    for alias in aliases:
        alias.symlink_to(launcher)
    version_output.side_effect = lambda path, _env: f"Nuke {Path(path).name.removeprefix('nuke')}.0v1 64 bit\n"
    node = make_nuke_script_node()
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path) as get_plugin,
        patch("execution.direct.subprocess.Popen"),
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        for alias in [*aliases, *aliases]:
            node.get_parameter_value.side_effect = {"script_path": str(script), "nuke_executable": str(alias)}.get
            click_open_in_nuke(node)

    assert version_output.call_count == 2
    assert [c.args[0] for c in get_plugin.call_args_list] == [15, 17, 15, 17]


def test_open_in_nuke_shares_a_probe_between_nodes_and_opens_each_script(
    tmp_path: Path, version_output: MagicMock
) -> None:
    executable = tmp_path / "Nuke"
    executable.touch()
    answer = threading.Event()
    version_output.side_effect = lambda *_: answer.wait(5) and "Nuke 15.1v3 64 bit\n"
    nodes = []
    for name in ("a.nk", "b.nk"):
        script = tmp_path / name
        script.touch()
        node = make_nuke_script_node()
        node.get_parameter_value.side_effect = {"script_path": str(script), "nuke_executable": str(executable)}.get
        nodes.append(node)
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        for node in nodes:
            node._open_in_nuke(MagicMock(), MagicMock())
        assert nodes[0]._version_probe is nodes[1]._version_probe
        answer.set()
        nodes[0]._version_probe.join()

    version_output.assert_called_once()
    startups = [Path(c.args[0][-1]).read_text(encoding="utf-8") for c in launch.call_args_list]
    assert [name for name in ("a.nk", "b.nk") if any(name in startup for startup in startups)] == ["a.nk", "b.nk"]


@pytest.mark.parametrize("probe_output", ["Nuke 15.1v3 64 bit\n", ""], ids=["version", "no-version"])
def test_open_in_nuke_drops_a_click_whose_node_was_deleted(
    tmp_path: Path, version_output: MagicMock, probe_output: str
) -> None:
    node, _ = _open_in_nuke_node(tmp_path)
    answer = threading.Event()
    version_output.side_effect = lambda *_: answer.wait(5) and probe_output
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        node._open_in_nuke(MagicMock(), MagicMock())
        node.after_node_deleted()
        answer.set()
        node._version_probe.join()

    launch.assert_not_called()
    node.emit_parameter_changes.assert_not_called()
    assert node._open_in_nuke_error.hide


def test_open_in_nuke_shows_the_button_loading_while_it_probes(tmp_path: Path, version_output: MagicMock) -> None:
    node, _ = _open_in_nuke_node(tmp_path)
    button = ParameterButton(name="open_in_nuke", label="Open in Nuke")
    node.add_parameter(button)
    answer = threading.Event()
    version_output.side_effect = lambda *_: answer.wait(5) and "Nuke 15.1v3 64 bit\n"
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path),
        patch("execution.direct.subprocess.Popen"),
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        node._open_in_nuke(MagicMock(), MagicMock())
        assert button.state == "loading"
        answer.set()
        node._version_probe.join()

    assert button.state == "normal"


def test_open_in_nuke_does_not_save_the_button_loading() -> None:
    with (
        engine_scope(MagicMock()),
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[]),
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        node = nuke_script_node.NukeScriptNode("NukeScriptNode1")
        button = node.get_parameter_by_name("open_in_nuke")
        assert isinstance(button, ParameterButton)

        button.state = "loading"

    assert button.ui_options["state"] == "loading"
    assert button.ui_options["loading_label"] == "Checking Nuke version"
    assert [state["trait_state"]["state"] for state in button.trait_states()] == ["normal"]


def test_open_in_nuke_shows_an_error_the_deferred_launch_raises(tmp_path: Path) -> None:
    node, _ = _open_in_nuke_node(tmp_path)
    button = ParameterButton(name="open_in_nuke", label="Open in Nuke")
    node.add_parameter(button)
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path),
        patch("execution.direct.subprocess.Popen", side_effect=ValueError("embedded null byte")),
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        click_open_in_nuke(node)

    assert node._open_in_nuke_error.value == "Open in Nuke failed: embedded null byte"
    assert button.state == "normal"
    node.emit_parameter_changes.assert_called_once()


def test_open_in_nuke_does_not_open_a_nuke_without_an_annotator_build(
    tmp_path: Path, version_output: MagicMock
) -> None:
    node, _ = _open_in_nuke_node(tmp_path)
    version_output.return_value = "Nuke 13.0v1 64 bit\n"
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        click_open_in_nuke(node)
        probed_error = node._open_in_nuke_error.value
        cached = click_open_in_nuke(node)

    launch.assert_not_called()
    assert "No Griptape Annotator plugin available for Nuke 13" in probed_error
    assert not cached.success
    assert "Nuke was not opened" in cached.details


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        pytest.param(NukeVersionProbeError("exited with code 23"), "exited with code 23", id="exit-code"),
        pytest.param(
            NukeVersionProbeError("did not finish within 10 seconds"), "did not finish within 10 seconds", id="timeout"
        ),
        pytest.param("Usage: launcher [options]\n", "printed no Nuke version line", id="unrecognised"),
    ],
)
def test_open_in_nuke_says_why_the_version_probe_failed(
    tmp_path: Path, version_output: MagicMock, failure: object, reason: str
) -> None:
    node, executable = _open_in_nuke_node(tmp_path)
    if isinstance(failure, Exception):
        version_output.side_effect = failure
    else:
        version_output.return_value = failure
    with patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine:
        engine.handle_request.side_effect = answer_config_requests({})
        click_open_in_nuke(node)

    assert node._open_in_nuke_error.value.startswith(f"`{executable} --version` {reason}.")
    assert "Usage" not in node._open_in_nuke_error.value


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

        result = click_open_in_nuke(node)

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
        "nuke.installations": {"Studio": {"launch_mode": "rez"}},
    }
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[]),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)

        result = click_open_in_nuke(node)

    assert result.success, result.details
    assert f"`{fallback} --version`" in node._open_in_nuke_error.value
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
