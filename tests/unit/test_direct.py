from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import runpy
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from execution import direct
from execution.direct import DirectSubprocessProvider, NukeLaunchError, NukeVersionProbeError
from execution.installations import LaunchMode, NukeInstallation, resolve_headless_launch
from execution.provider import JobStatus
from nuke_runner.manifest import JobManifest, ManifestOutput

_LICENSE_SERVER = "4101@licence.example"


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


def _mock_process(poll_return: int | None = None) -> MagicMock:
    proc = MagicMock()
    proc.poll.return_value = poll_return
    proc.returncode = poll_return
    proc.wait.return_value = poll_return if poll_return is not None else 0
    proc.stdout = StringIO()
    proc.stderr = StringIO()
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
    env = {"foundry_LICENSE": _LICENSE_SERVER, "OCIO": "/ocio/config"}
    provider = DirectSubprocessProvider(launch, env=env)
    process = _mock_process(poll_return=2)
    diagnostic = f"Licence lookup failed for {_LICENSE_SERVER}"
    process.stderr = StringIO(diagnostic)
    with patch("execution.direct.subprocess.Popen", return_value=process) as start:
        handle = provider.submit(_make_manifest())
    argv = start.call_args.args[0]
    payload = json.loads(Path(argv[argv.index("--manifest") + 1]).read_text(encoding="utf-8"))
    result = provider.result(handle)

    assert start.call_args.kwargs["env"] == env
    assert "env" not in payload
    assert result.stderr_tail == [diagnostic]


@pytest.mark.parametrize("gui", [False, True], ids=["headless", "gui"])
def test_launcher_errors_keep_the_license_server_and_original_error(nuke_executable: Path, gui: bool) -> None:
    env = {"foundry_LICENSE": _LICENSE_SERVER}
    launch = resolve_headless_launch(str(nuke_executable), "runner.py", None)
    provider = DirectSubprocessProvider(launch, env=env)

    def start() -> None:
        if gui:
            provider.launch_gui([str(nuke_executable)], env)
        else:
            provider.submit(_make_manifest())

    launch_error = OSError(f"Could not use {_LICENSE_SERVER}")
    with patch("execution.direct.subprocess.Popen", side_effect=launch_error):
        with pytest.raises(NukeLaunchError) as error:
            start()

    assert str(launch_error) in str(error.value)
    assert error.value.__cause__ is launch_error


def test_streamed_stderr_keeps_the_license_server(nuke_executable: Path) -> None:
    launch = resolve_headless_launch(str(nuke_executable), "runner.py", None)
    provider = DirectSubprocessProvider(launch, env={"foundry_LICENSE": _LICENSE_SERVER})
    process = _mock_process(poll_return=2)
    diagnostic = f"Licence lookup failed for {_LICENSE_SERVER}"
    process.stderr = StringIO(f"{diagnostic}\n")
    with patch("execution.direct.subprocess.Popen", return_value=process):
        handle = provider.submit(_make_manifest())

    logs = list(provider.stream_logs(handle))
    provider.cancel(handle)

    assert logs == [diagnostic]


def test_completion_diagnostic_keeps_the_license_server(nuke_executable: Path) -> None:
    launch = resolve_headless_launch(str(nuke_executable), "runner.py", None)
    provider = DirectSubprocessProvider(launch, env={"foundry_LICENSE": _LICENSE_SERVER})
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process(poll_return=0)) as start:
        handle = provider.submit(_make_manifest())
    Path(start.call_args.args[0][-1]).touch()
    manifest_error = OSError(f"No response from {_LICENSE_SERVER}")

    with patch("execution.direct.json.load", side_effect=manifest_error):
        result = provider.result(handle)

    assert result.status is JobStatus.FAILED
    assert result.completion_error == f"Could not read Nuke runner output manifest: {manifest_error}"


def test_submit_returns_unique_handles_per_call(provider: DirectSubprocessProvider) -> None:
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process()):
        h1 = provider.submit(_make_manifest())
        h2 = provider.submit(_make_manifest())
    assert h1 != h2


def test_status_returns_running_while_process_active(provider: DirectSubprocessProvider) -> None:
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process(poll_return=None)):
        handle = provider.submit(_make_manifest())
    assert provider.status(handle) == JobStatus.RUNNING


def test_explicit_empty_output_manifest_confirms_runner_completion(provider: DirectSubprocessProvider) -> None:
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process(poll_return=0)) as launch:
        handle = provider.submit(_make_manifest())
    Path(launch.call_args.args[0][-1]).write_text('{"succeeded": true, "outputs": {}}', encoding="utf-8")

    status = provider.status(handle)
    result = provider.result(handle)

    assert status is JobStatus.SUCCEEDED
    assert result.status is JobStatus.SUCCEEDED
    assert result.outputs == {}
    assert result.completion_error is None


@pytest.mark.parametrize(
    ("manifest_text", "diagnostic"),
    [
        pytest.param(None, "did not write", id="missing"),
        pytest.param('{"outputs":', "invalid", id="malformed-json"),
        pytest.param("[]", "succeeded", id="wrong-top-level-type"),
        pytest.param('{"succeeded": true}', "outputs", id="missing-outputs"),
        pytest.param('{"succeeded": true, "outputs": []}', "outputs", id="wrong-outputs-type"),
        pytest.param('{"succeeded": true, "outputs": {"image": 1}}', "string", id="wrong-output-path-type"),
        pytest.param('{"outputs": {}}', "succeeded", id="missing-outcome"),
        pytest.param('{"succeeded": 1, "outputs": {}}', "succeeded", id="nonboolean-outcome"),
    ],
)
def test_zero_exit_without_valid_completion_fails_and_cleans_up(
    provider: DirectSubprocessProvider, manifest_text: str | None, diagnostic: str
) -> None:
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process(poll_return=0)) as launch:
        handle = provider.submit(_make_manifest())
    input_path, output_path = (Path(path) for path in launch.call_args.args[0][4::2])
    if manifest_text is not None:
        output_path.write_text(manifest_text, encoding="utf-8")

    status = provider.status(handle)
    result = provider.result(handle)

    assert status is JobStatus.FAILED
    assert result.status is JobStatus.FAILED
    assert result.return_code == 0
    assert result.completion_error is not None and diagnostic in result.completion_error
    assert not input_path.exists()
    assert not output_path.exists()
    with pytest.raises(KeyError):
        provider.status(handle)


def test_wrapper_zero_exit_cannot_hide_runner_failure(provider: DirectSubprocessProvider) -> None:
    process = _mock_process(poll_return=0)
    manifest = JobManifest(
        script="/path/to/comp.nk",
        outputs={
            "beauty": ManifestOutput("/tmp/beauty.png", "Write1"),
            "matte": ManifestOutput("/tmp/matte.png", "Write2"),
        },
    )
    with patch("execution.direct.subprocess.Popen", return_value=process) as launch:
        handle = provider.submit(manifest)
    runner = Path(__file__).resolve().parents[2] / "nuke_runner" / "runner.py"
    nuke = MagicMock()
    nuke.execute.side_effect = [None, RuntimeError("Write failed")]
    with (
        patch.object(sys, "argv", [str(runner), *launch.call_args.args[0][3:]]),
        patch.object(sys, "path", sys.path.copy()),
        patch.dict(sys.modules, {"nuke": nuke}),
    ):
        with pytest.raises(SystemExit) as runner_exit:
            runpy.run_path(str(runner), run_name="__main__")
    completion = json.loads(Path(launch.call_args.args[0][-1]).read_text(encoding="utf-8"))
    assert runner_exit.value.code == 1
    assert nuke.execute.call_args_list == [call("Write1", 1001, 1001), call("Write2", 1001, 1001)]
    assert completion == {"succeeded": False, "outputs": {}}

    status = provider.status(handle)
    result = provider.result(handle)

    assert status is JobStatus.FAILED
    assert result.status is JobStatus.FAILED
    assert result.return_code == 0
    assert result.completion_error == "Nuke runner reported failure."
    assert result.outputs == {}


@pytest.mark.parametrize("initial_manifest", [None, "{"], ids=["missing", "truncated"])
def test_result_rechecks_runner_confirmation_after_a_provisional_failure(
    provider: DirectSubprocessProvider, initial_manifest: str | None
) -> None:
    # Given the launcher exited before the runner finished writing its manifest.
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process(poll_return=0)) as launch:
        handle = provider.submit(_make_manifest())
    input_path, output_path = (Path(path) for path in launch.call_args.args[0][4::2])
    if initial_manifest is not None:
        output_path.write_text(initial_manifest, encoding="utf-8")

    # When a caller polls, then collects the result after runner confirmation.
    status = provider.status(handle)
    output_path.write_text('{"succeeded": true, "outputs": {"image": "/tmp/out.png"}}', encoding="utf-8")
    result = provider.result(handle)

    assert status is JobStatus.FAILED
    assert result.status is JobStatus.SUCCEEDED
    assert result.outputs == {"image": "/tmp/out.png"}
    assert result.completion_error is None
    assert not input_path.exists()
    assert not output_path.exists()


@pytest.mark.parametrize("error_type", [OSError, asyncio.CancelledError])
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_collection_failure_stops_the_child_before_removing_manifests(
    provider: DirectSubprocessProvider, error_type: type[BaseException], stream: str
) -> None:
    process = _mock_process()
    broken_pipe = MagicMock(spec=StringIO)
    broken_pipe.readline.side_effect = error_type
    setattr(process, stream, broken_pipe)
    with patch("execution.direct.subprocess.Popen", return_value=process) as launch:
        handle = provider.submit(_make_manifest())
    manifest, output_manifest = (Path(path) for path in launch.call_args.args[0][4::2])
    output_manifest.touch()

    def wait(*, timeout: float) -> int:
        assert timeout > 0
        assert manifest.is_file()
        assert output_manifest.is_file()
        process.returncode = -1
        return -1

    process.wait.side_effect = wait
    with pytest.raises(error_type):
        provider.result(handle)

    process.terminate.assert_called_once()
    process.wait.assert_called_once()
    assert not manifest.exists()
    assert not output_manifest.exists()
    with pytest.raises(KeyError):
        provider.status(handle)


def test_submit_uses_replacement_for_undecodable_subprocess_logs(provider: DirectSubprocessProvider) -> None:
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process()) as launch:
        handle = provider.submit(_make_manifest())
    provider.result(handle)

    assert launch.call_args.kwargs["text"] is True
    assert launch.call_args.kwargs["errors"] == "replace"


def test_output_manifest_directory_does_not_mask_completion_failure(provider: DirectSubprocessProvider) -> None:
    with patch("execution.direct.subprocess.Popen", return_value=_mock_process(poll_return=0)) as launch:
        handle = provider.submit(_make_manifest())
    input_path, output_path = (Path(path) for path in launch.call_args.args[0][4::2])
    output_path.mkdir()

    result = provider.result(handle)

    assert result.status is JobStatus.FAILED
    assert result.completion_error is not None and "Could not read" in result.completion_error
    assert not input_path.exists()
    assert output_path.is_dir()
    with pytest.raises(KeyError):
        provider.status(handle)


@pytest.mark.parametrize("manifest_text", [None, "{"], ids=["missing", "invalid"])
def test_nonzero_exit_preserves_exit_code_and_stderr(
    provider: DirectSubprocessProvider, manifest_text: str | None
) -> None:
    process = _mock_process(poll_return=2)
    process.stderr = StringIO("Nuke could not render")
    with patch("execution.direct.subprocess.Popen", return_value=process) as launch:
        handle = provider.submit(_make_manifest())
    input_path, output_path = (Path(path) for path in launch.call_args.args[0][4::2])
    if manifest_text is not None:
        output_path.write_text(manifest_text, encoding="utf-8")

    status = provider.status(handle)
    result = provider.result(handle)

    assert status is JobStatus.FAILED
    assert result.status is JobStatus.FAILED
    assert result.return_code == 2
    assert result.stderr_tail == ["Nuke could not render"]
    assert result.completion_error is None
    assert not input_path.exists()
    assert not output_path.exists()


def test_cancel_kills_process_if_sigterm_not_honoured(provider: DirectSubprocessProvider) -> None:
    proc = _mock_process()
    proc.returncode = None
    with patch("execution.direct.subprocess.Popen", return_value=proc) as launch:
        handle = provider.submit(_make_manifest())
    input_path, output_path = (Path(path) for path in launch.call_args.args[0][4::2])
    output_path.touch()

    def wait(timeout: float | None = None) -> int:
        assert input_path.exists() and output_path.exists()
        if timeout is not None:
            assert timeout > 0
            raise subprocess.TimeoutExpired("Nuke", timeout)
        proc.returncode = -1
        return -1

    proc.wait.side_effect = wait
    provider.cancel(handle)

    assert proc.mock_calls == [call.poll(), call.terminate(), call.wait(timeout=5), call.kill(), call.wait()]
    assert not input_path.exists() and not output_path.exists()
    assert proc.stderr.closed
    assert handle not in provider._jobs


def test_result_parses_output_paths_from_output_manifest_file(provider: DirectSubprocessProvider) -> None:
    proc = _mock_process(poll_return=0)
    proc.returncode = 0

    with patch("execution.direct.subprocess.Popen", return_value=proc):
        handle = provider.submit(_make_manifest())

    out_manifest_path = provider._jobs[handle].output_manifest_path
    with open(out_manifest_path, "w") as f:
        json.dump({"succeeded": True, "outputs": {"graded_image": "/tmp/out.png"}}, f)

    result = provider.result(handle)
    assert result.status == JobStatus.SUCCEEDED
    assert result.outputs["graded_image"] == "/tmp/out.png"
    assert result.return_code == 0


@pytest.mark.parametrize("return_code", [0, 1])
def test_result_keeps_stdout_and_stderr(provider: DirectSubprocessProvider, return_code: int) -> None:
    proc = _mock_process(poll_return=return_code)
    proc.stdout = StringIO("script callback\n")
    proc.stderr = StringIO("runner diagnostic\n")
    with patch("execution.direct.subprocess.Popen", return_value=proc):
        handle = provider.submit(_make_manifest())
    if return_code == 0:
        Path(provider._jobs[handle].output_manifest_path).write_text(
            json.dumps({"succeeded": True, "outputs": {}}), encoding="utf-8"
        )
    result = provider.result(handle)

    assert result.return_code == return_code
    assert result.status is (JobStatus.FAILED if return_code else JobStatus.SUCCEEDED)
    assert result.stdout_diagnostics == ["script callback"]
    assert result.stderr_tail == ["runner diagnostic"]
    assert result.stderr_diagnostics == [(logging.INFO, "runner diagnostic")]


@pytest.mark.parametrize(
    ("stdout_count", "omitted"),
    [pytest.param(99, 0, id="100-lines"), pytest.param(100, 2, id="101-lines")],
)
def test_diagnostic_budget_covers_both_streams_and_reserves_the_omission_warning(
    provider: DirectSubprocessProvider, stdout_count: int, omitted: int
) -> None:
    process = _mock_process(poll_return=1)
    stdout = [f"progress {i}" for i in range(stdout_count)]
    process.stdout = StringIO("\n".join(stdout))
    process.stderr = StringIO("FATAL: early diagnostic\n")
    with patch("execution.direct.subprocess.Popen", return_value=process):
        handle = provider.submit(_make_manifest())

    result = provider.result(handle)

    assert result.stderr_diagnostics == [(logging.ERROR, "FATAL: early diagnostic")]
    assert result.stdout_diagnostics == stdout[omitted:]
    assert result.omitted_log_lines == omitted


def test_submit_rechecks_executable_in_prepared_launch(
    provider: DirectSubprocessProvider, nuke_executable: Path
) -> None:
    launch = resolve_headless_launch(str(nuke_executable), "/opt/runner.py", None)
    launch.validate()
    nuke_executable.unlink()

    with patch("execution.direct.subprocess.Popen") as start_process:
        with pytest.raises(NukeLaunchError, match="Nuke executable not found"):
            provider.submit(_make_manifest())

    start_process.assert_not_called()
    assert list(nuke_executable.parent.iterdir()) == []


@pytest.mark.parametrize("error_number", [errno.ENOENT, errno.EACCES], ids=["missing", "permission-denied"])
def test_failed_submission_leaves_no_manifests_or_registered_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_number: int
) -> None:
    monkeypatch.setattr("execution.direct.tempfile.tempdir", str(tmp_path))
    installation = NukeInstallation("Studio", "", launch_mode=LaunchMode.REZ)
    launch = resolve_headless_launch("", "runner.py", installation)
    provider = DirectSubprocessProvider(launch, env={})
    launch_error = OSError(error_number, os.strerror(error_number))
    with patch("execution.direct.subprocess.Popen", side_effect=launch_error):
        with pytest.raises(OSError, match="rez-env") as raised:
            provider.submit(_make_manifest())

    assert os.strerror(error_number) in str(raised.value)
    assert list(tmp_path.iterdir()) == []
    assert not provider._jobs


@pytest.mark.parametrize("stage", ["create", "write"])
def test_manifest_setup_failure_leaves_no_tempfiles_or_registered_job(
    provider: DirectSubprocessProvider, tmp_path: Path, nuke_executable: Path, stage: str
) -> None:
    from tempfile import NamedTemporaryFile

    @contextmanager
    def fail_setup(**kwargs):
        error = OSError(errno.ENOSPC, "temporary filesystem full")
        if stage == "create":
            raise error
        with NamedTemporaryFile(**kwargs) as manifest:
            write = manifest.write

            def fail_write(payload: str) -> None:
                write(payload[:5])
                raise error

            with patch.object(manifest, "write", side_effect=fail_write):
                yield manifest

    with (
        patch("execution.direct.tempfile.NamedTemporaryFile", side_effect=fail_setup),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        with pytest.raises(NukeLaunchError, match="Could not write Nuke job manifest.*temporary filesystem full"):
            provider.submit(_make_manifest())

    launch.assert_not_called()
    assert set(tmp_path.iterdir()) == {nuke_executable}
    assert not provider._jobs


def test_cancelled_submission_leaves_no_manifests_or_registered_job(
    provider: DirectSubprocessProvider, tmp_path: Path, nuke_executable: Path
) -> None:
    with patch("execution.direct.subprocess.Popen", side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            provider.submit(_make_manifest())

    assert set(tmp_path.iterdir()) == {nuke_executable}
    assert not provider._jobs


def test_result_cleans_up_manifest_tempfiles(provider: DirectSubprocessProvider) -> None:
    proc = _mock_process(poll_return=0)
    proc.returncode = 0

    with patch("execution.direct.subprocess.Popen", return_value=proc):
        handle = provider.submit(_make_manifest())

    manifest_path = provider._jobs[handle].manifest_path
    out_manifest_path = provider._jobs[handle].output_manifest_path
    assert os.path.exists(manifest_path)

    # Create the output manifest so the cleanup assertion is non-trivial.
    with open(out_manifest_path, "w") as f:
        json.dump({"succeeded": True, "outputs": {}}, f)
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
