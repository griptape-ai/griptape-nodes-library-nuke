from __future__ import annotations

import itertools
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from execution.direct import DirectSubprocessProvider
from execution.installations import resolve_headless_launch
from execution.provider import JobStatus
from nuke_runner.manifest import JobManifest


def _make_manifest(**kwargs: object) -> JobManifest:
    defaults: dict[str, object] = {"script": "/path/to/comp.nk"}
    defaults.update(kwargs)
    return JobManifest(**defaults)  # type: ignore[arg-type]


@pytest.fixture
def nuke_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("execution.direct.tempfile.tempdir", str(tmp_path))
    executable = tmp_path / "Nuke.exe"
    executable.touch()
    return executable


@pytest.fixture
def provider(nuke_executable: Path) -> DirectSubprocessProvider:
    return DirectSubprocessProvider(resolve_headless_launch(str(nuke_executable), "/opt/runner.py", None))


def _mock_process(poll_return: int | None = None, communicate_stdout: str = "") -> MagicMock:
    proc = MagicMock()
    proc.poll.return_value = poll_return
    proc.communicate.return_value = (communicate_stdout, "")
    proc.returncode = poll_return if poll_return is not None else 0
    proc.stderr = iter([])
    return proc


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


def test_submit_writes_manifest_env_into_subprocess_env(provider: DirectSubprocessProvider) -> None:
    manifest = _make_manifest(env={"foundry_LICENSE": "4101@lic.studio.com", "OCIO": "/ocio/config"})
    with patch("execution.direct.subprocess.Popen") as mock_popen:
        mock_popen.return_value = _mock_process()
        provider.submit(manifest)

    env_kwarg = mock_popen.call_args[1]["env"]
    assert env_kwarg["foundry_LICENSE"] == "4101@lic.studio.com"
    assert env_kwarg["OCIO"] == "/ocio/config"


def test_submit_strips_engine_python_vars_from_nuke_env(monkeypatch, provider: DirectSubprocessProvider) -> None:
    """The engine's 3.12 venv must not shadow Nuke's own bundled interpreter."""
    monkeypatch.setenv("PYTHONPATH", "/engine/.venv/lib/python3.12/site-packages")
    monkeypatch.setenv("PYTHONHOME", "/engine/.venv")
    monkeypatch.setenv("PYTHONEXECUTABLE", "/engine/.venv/bin/python")
    monkeypatch.setenv("VIRTUAL_ENV", "/engine/.venv")

    with patch("execution.direct.subprocess.Popen") as mock_popen:
        mock_popen.return_value = _mock_process()
        provider.submit(_make_manifest())

    env_kwarg = mock_popen.call_args[1]["env"]
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONEXECUTABLE", "VIRTUAL_ENV"):
        assert key not in env_kwarg


def test_submit_lets_manifest_env_reinstate_a_stripped_var(monkeypatch, provider: DirectSubprocessProvider) -> None:
    """Stripping happens before overrides, so a caller can still set these deliberately."""
    monkeypatch.setenv("PYTHONPATH", "/engine/.venv/lib/python3.12/site-packages")

    manifest = _make_manifest(env={"PYTHONPATH": "/studio/nuke/pythonpath"})
    with patch("execution.direct.subprocess.Popen") as mock_popen:
        mock_popen.return_value = _mock_process()
        provider.submit(manifest)

    assert mock_popen.call_args[1]["env"]["PYTHONPATH"] == "/studio/nuke/pythonpath"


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
