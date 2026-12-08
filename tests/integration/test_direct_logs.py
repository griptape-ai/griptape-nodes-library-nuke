from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from execution.direct import DirectSubprocessProvider
from execution.installations import HeadlessLaunch
from execution.provider import JobStatus
from nuke_runner.manifest import JobManifest


@pytest.mark.parametrize(
    ("script", "diagnostic"),
    [
        pytest.param("pass", "did not write an output manifest", id="no-manifest"),
        pytest.param(
            "from pathlib import Path; import sys; Path(sys.argv[-1]).write_text('{', encoding='utf-8')",
            "wrote an invalid output manifest",
            id="truncated-json",
        ),
    ],
)
def test_zero_exit_without_runner_confirmation_fails_and_removes_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, diagnostic: str
) -> None:
    monkeypatch.setattr("execution.direct.tempfile.tempdir", str(tmp_path))
    launch = HeadlessLaunch((sys.executable, "-c", script), "unused", requires_local_executable=False)
    provider = DirectSubprocessProvider(launch, env=os.environ)

    handle = provider.submit(JobManifest(script="unused.nk"))
    result = provider.result(handle)

    assert result.return_code == 0
    assert result.status is JobStatus.FAILED
    assert result.completion_error is not None and diagnostic in result.completion_error
    assert list(tmp_path.iterdir()) == []


def test_collects_bounded_diagnostics_from_both_pipes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("execution.direct.tempfile.tempdir", str(tmp_path))
    script = """
import os
import sys
import threading

watchdog = threading.Timer(10, os._exit, args=(3,))
watchdog.daemon = True
watchdog.start()

def write_stdout():
    sys.stdout.write('stdout progress\\n' * 4000 + 'stdout finished\\n')
    sys.stdout.flush()

writer = threading.Thread(target=write_stdout)
writer.start()
sys.stderr.write('ERROR: early failure\\n')
sys.stderr.write('WARNING: ' + 'x' * 100000 + '\\n')
sys.stderr.write('stderr progress\\n' * 4000 + 'stderr finished')
sys.stderr.flush()
writer.join()
sys.exit(8)
"""
    launch = HeadlessLaunch((sys.executable, "-c", script), "unused", requires_local_executable=False)
    provider = DirectSubprocessProvider(launch, env=os.environ)

    result = provider.result(provider.submit(JobManifest(script="unused.nk")))

    assert result.status is JobStatus.FAILED
    assert result.return_code == 8
    assert result.stdout[-1] == "stdout finished"
    assert result.log[-1] == "stderr finished"
    assert "ERROR: early failure" in result.stderr_diagnostics
    warnings = [line for line in result.stderr_diagnostics if line.startswith("WARNING:")]
    assert len(warnings) == 1 and len(warnings[0]) <= 1024
    assert len(result.stdout) <= 100
    assert len(result.stderr_diagnostics) <= 100
    assert len(result.log) <= 20
    assert result.omitted_log_lines == 8004 - len(result.stdout) - len(result.stderr_diagnostics)
    assert list(tmp_path.iterdir()) == []
