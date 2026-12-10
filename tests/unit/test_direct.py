from __future__ import annotations

import itertools
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from execution import direct
from execution.direct import DirectSubprocessProvider, NukeVersionProbeError
from execution.installations import resolve_headless_launch
from execution.provider import JobStatus
from nuke_runner.manifest import JobManifest


def _make_manifest() -> JobManifest:
    return JobManifest(script="/path/to/comp.nk")


@pytest.fixture
def nuke_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("execution.direct.tempfile.tempdir", str(tmp_path))
    executable = tmp_path / "Nuke.exe"
    executable.touch()
    return executable


@pytest.fixture
def provider(nuke_executable: Path) -> DirectSubprocessProvider:
    launch = resolve_headless_launch(str(nuke_executable), "/opt/runner.py", None)
    return DirectSubprocessProvider(launch, env={})


def _mock_process(poll_return: int | None = None, communicate_stdout: str = "") -> MagicMock:
    proc = MagicMock()
    proc.poll.return_value = poll_return
    proc.communicate.return_value = (communicate_stdout, "")
    proc.returncode = poll_return if poll_return is not None else 0
    proc.stderr = iter([])
    return proc


def test_provider_requires_an_explicit_child_environment(nuke_executable: Path) -> None:
    launch = resolve_headless_launch(str(nuke_executable), "runner.py", None)
    with pytest.raises(TypeError, match="env"):
        DirectSubprocessProvider(launch)  # pyright: ignore[reportCallIssue]


def test_submit_spawns_nuke_with_correct_args(provider: DirectSubprocessProvider, nuke_executable: Path) -> None:
    with patch("execution.direct.subprocess.Popen") as mock_popen:
        mock_popen.return_value = _mock_process()
        handle = provider.submit(_make_manifest())

    args = mock_popen.call_args[0][0]
    assert args[0] == str(nuke_executable)
    assert args[1] == "-t"
    assert args[2] == "/opt/runner.py"
    assert args[3] == "--manifest"
    assert args[4].endswith(".json")
    assert args[5] == "--output-manifest"
    assert args[6].endswith(".out.json")
    assert handle  # non-empty UUID string


def test_submit_passes_environment_without_serialising_it_and_keeps_the_license_in_stderr(
    nuke_executable: Path,
) -> None:
    launch = resolve_headless_launch(str(nuke_executable), "runner.py", None)
    env = {"foundry_LICENSE": "4101@licence.example", "OCIO": "/ocio/config"}
    provider = DirectSubprocessProvider(launch, env=env)
    process = _mock_process(poll_return=2)
    diagnostic = "Licence lookup failed for 4101@licence.example"
    process.communicate.return_value = ("", diagnostic)
    with patch("execution.direct.subprocess.Popen", return_value=process) as start:
        handle = provider.submit(_make_manifest())
    argv = start.call_args.args[0]
    payload = json.loads(Path(argv[argv.index("--manifest") + 1]).read_text(encoding="utf-8"))
    result = provider.result(handle)

    assert start.call_args.kwargs["env"] == env
    assert "env" not in payload
    assert result.log == [diagnostic]


def test_submit_returns_unique_handles_per_call(provider: DirectSubprocessProvider) -> None:
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process()):
        h1 = provider.submit(_make_manifest())
        h2 = provider.submit(_make_manifest())
    assert h1 != h2


def test_status_returns_running_while_process_active(provider: DirectSubprocessProvider) -> None:
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process(poll_return=None)):
        handle = provider.submit(_make_manifest())
    assert provider.status(handle) == JobStatus.RUNNING


def test_status_returns_succeeded_on_zero_exit_code(provider: DirectSubprocessProvider) -> None:
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process(poll_return=0)):
        handle = provider.submit(_make_manifest())
    assert provider.status(handle) == JobStatus.SUCCEEDED


def test_status_returns_failed_on_nonzero_exit_code(provider: DirectSubprocessProvider) -> None:
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process(poll_return=1)):
        handle = provider.submit(_make_manifest())
    assert provider.status(handle) == JobStatus.FAILED


def test_cancel_kills_process_if_sigterm_not_honoured(provider: DirectSubprocessProvider) -> None:
    proc = _mock_process()
    proc.poll.return_value = None  # never exits on its own

    with patch("execution.direct.subprocess.Popen", return_value=proc):
        handle = provider.submit(_make_manifest())

    with patch("execution.direct.time.monotonic", side_effect=itertools.chain([0.0], itertools.repeat(100.0))):
        with patch("execution.direct.time.sleep"):
            provider.cancel(handle)

    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()
    proc.wait.assert_called_once()


def test_result_parses_output_paths_from_output_manifest_file(provider: DirectSubprocessProvider) -> None:
    proc = _mock_process(poll_return=0)
    proc.returncode = 0

    with patch("execution.direct.subprocess.Popen", return_value=proc):
        handle = provider.submit(_make_manifest())

    # Write a fake output manifest where the runner would have written it
    out_manifest_path = provider._output_manifest_paths[handle]
    with open(out_manifest_path, "w") as f:
        json.dump({"outputs": {"graded_image": "/tmp/out.png"}}, f)

    result = provider.result(handle)
    assert result.status == JobStatus.SUCCEEDED
    assert result.outputs["graded_image"] == "/tmp/out.png"
    assert result.return_code == 0


@pytest.mark.parametrize("return_code", [0, 1])
def test_result_keeps_stdout_and_stderr(return_code: int, provider: DirectSubprocessProvider) -> None:
    proc = _mock_process()
    proc.returncode = return_code
    proc.communicate.return_value = ("script callback\n", "runner diagnostic\n")
    with patch("execution.direct.subprocess.Popen", return_value=proc):
        handle = provider.submit(_make_manifest())
    result = provider.result(handle)

    assert result.return_code == return_code
    assert result.stdout == ["script callback"]
    assert result.log == ["runner diagnostic"]


def test_result_cleans_up_manifest_tempfiles(provider: DirectSubprocessProvider) -> None:
    proc = _mock_process(poll_return=0)
    proc.returncode = 0

    with patch("execution.direct.subprocess.Popen", return_value=proc):
        handle = provider.submit(_make_manifest())

    manifest_path = provider._manifest_paths[handle]
    out_manifest_path = provider._output_manifest_paths[handle]
    assert os.path.exists(manifest_path)

    # Create the output manifest so the cleanup assertion is non-trivial.
    with open(out_manifest_path, "w") as f:
        json.dump({"outputs": {}}, f)
    assert os.path.exists(out_manifest_path)

    provider.result(handle)
    assert not os.path.exists(manifest_path)
    assert not os.path.exists(out_manifest_path)


def _script(path: Path, body: str) -> str:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell script as the executable")


def _stops(pid: int) -> bool:
    for _ in range(50):
        # A killed process may linger as a zombie until something reaps it.
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
        if not state.stdout.strip().startswith(("S", "R", "D", "T")):
            return True
        time.sleep(0.1)
    return False


@posix_only
def test_version_output_returns_what_the_executable_prints(tmp_path: Path) -> None:
    nuke = _script(tmp_path / "nuke", 'echo "Nuke 17.0v1 64 bit x86_64 $1"; echo "$PROBE_ENV" >&2')

    output = DirectSubprocessProvider.version_output(nuke, {"PROBE_ENV": "from-env"})

    assert output.splitlines() == ["Nuke 17.0v1 64 bit x86_64 --version", "from-env"]


@posix_only
@pytest.mark.parametrize(
    ("body", "reason"),
    [
        pytest.param('echo "Nuke 17.0v1 64 bit"; exit 23', "exited with code 23", id="exit-code"),
        pytest.param("kill -TERM $$", f"was stopped by signal {signal.SIGTERM}", id="signal"),
    ],
)
def test_version_output_says_why_the_executable_failed(tmp_path: Path, body: str, reason: str) -> None:
    nuke = _script(tmp_path / "nuke", body)

    with pytest.raises(NukeVersionProbeError, match=f"^{reason}$"):
        DirectSubprocessProvider.version_output(nuke, {})


@posix_only
def test_version_output_says_why_the_executable_could_not_start(tmp_path: Path) -> None:
    nuke = _script(tmp_path / "nuke", "echo unreachable")
    Path(nuke).chmod(0o644)

    with pytest.raises(NukeVersionProbeError, match="^could not start: Permission denied$"):
        DirectSubprocessProvider.version_output(nuke, {})


@posix_only
def test_version_output_stops_a_launcher_and_what_it_started_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = tmp_path / "started.pid"
    launcher = _script(tmp_path / "launcher", f"sleep 30 & echo $! > {started}; wait")
    monkeypatch.setattr("execution.direct._VERSION_PROBE_TIMEOUT_SECONDS", 1)

    with pytest.raises(NukeVersionProbeError, match="^did not finish within 1 seconds$"):
        DirectSubprocessProvider.version_output(launcher, {})

    assert _stops(int(started.read_text(encoding="utf-8")))


@posix_only
def test_version_output_stops_what_a_launcher_left_running(tmp_path: Path) -> None:
    started = tmp_path / "started.pid"
    launcher = _script(tmp_path / "launcher", f"sleep 30 & echo $! > {started}; echo 'launcher 1.0'")

    assert DirectSubprocessProvider.version_output(launcher, {}) == "launcher 1.0\n"

    assert _stops(int(started.read_text(encoding="utf-8")))


@posix_only
def test_exit_stops_a_probe_still_running_and_what_it_started(tmp_path: Path) -> None:
    started = tmp_path / "started.pid"
    launcher = _script(tmp_path / "launcher", f"sleep 30 & echo $! > {started}; wait")
    errors: list[NukeVersionProbeError] = []

    def run_probe() -> None:
        try:
            DirectSubprocessProvider.version_output(launcher, {})
        except NukeVersionProbeError as exc:
            errors.append(exc)

    probe = threading.Thread(target=run_probe, daemon=True)
    probe.start()
    for _ in range(50):
        if started.exists() and started.read_text(encoding="utf-8").strip():
            break
        time.sleep(0.1)

    direct._stop_live_probes()

    assert _stops(int(started.read_text(encoding="utf-8")))
    probe.join(5)
    assert [str(error) for error in errors] == [f"was stopped by signal {signal.SIGKILL}"]


@pytest.mark.parametrize("error", [FileNotFoundError(2, "No such file or directory"), PermissionError("denied")])
def test_version_output_reports_an_executable_that_cannot_start(error: OSError) -> None:
    with (
        patch("execution.direct.subprocess.Popen", side_effect=error),
        pytest.raises(NukeVersionProbeError, match="^could not start: "),
    ):
        DirectSubprocessProvider.version_output("/opt/nuke", {})
