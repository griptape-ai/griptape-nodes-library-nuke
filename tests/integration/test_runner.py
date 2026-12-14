from __future__ import annotations

import os
import pathlib

import pytest

from execution.direct import DirectSubprocessProvider, sanitize_nuke_launch_env
from execution.installations import resolve_headless_launch
from execution.provider import JobStatus
from nuke_runner.manifest import JobManifest, ManifestOutput

NUKE_EXE = os.environ.get("NUKE_EXECUTABLE")
RUNNER = os.path.join(os.path.dirname(__file__), "..", "..", "nuke_runner", "runner.py")
FIXTURE = os.path.join(os.path.dirname(__file__), "..", "unit", "fixtures", "constant_write.nk")

pytestmark = pytest.mark.skipif(not NUKE_EXE, reason="NUKE_EXECUTABLE not set")


def test_runner_executes_constant_write_node_and_produces_output(tmp_path: pathlib.Path) -> None:
    assert NUKE_EXE is not None
    out_path = str(tmp_path / "output.png")
    manifest = JobManifest(
        script=os.path.abspath(FIXTURE),
        outputs={"result": ManifestOutput(path=out_path, node="ConstantOutput")},
        frame_range=[1, 1],
    )
    launch = resolve_headless_launch(NUKE_EXE, os.path.abspath(RUNNER), None)
    env = sanitize_nuke_launch_env(os.environ, {})
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    provider = DirectSubprocessProvider(launch, env=env)
    handle = provider.submit(manifest)
    result = provider.result(handle)

    assert result.status is JobStatus.SUCCEEDED, result.completion_error or "\n".join(result.stderr_tail)
    assert result.outputs.get("result") == out_path
    assert os.path.exists(out_path), "output PNG was not written"
