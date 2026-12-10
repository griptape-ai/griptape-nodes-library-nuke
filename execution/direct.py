from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING

from execution.provider import JobResult, JobStatus

if TYPE_CHECKING:
    from execution.installations import HeadlessLaunch
    from nuke_runner.manifest import JobManifest

_CANCEL_GRACE_SECONDS = 5
# A wrapper or launcher that ignores --version may start Nuke itself; do not wait on it for long.
_VERSION_PROBE_TIMEOUT_SECONDS = 10

# Inherited Qt plugins and Python settings can load extensions built for the engine's ABI
# into Nuke's bundled interpreter. Explicit overrides can reinstate these variables.
_STRIPPED_ENV_VARS = frozenset(
    ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONEXECUTABLE", "VIRTUAL_ENV")
)


def sanitize_nuke_launch_env(base_env: Mapping[str, str], overrides: Mapping[str, str]) -> dict[str, str]:
    return {**{key: value for key, value in base_env.items() if key not in _STRIPPED_ENV_VARS}, **overrides}


def _kill_process_tree(process: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, check=False)  # noqa: S607
    process.kill()
    process.wait()
    _kill_process_group(process)


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    # The session outlives its leader, so this also stops a Nuke that a launcher started and left running.
    # Windows has no equivalent once the launcher has exited.
    if sys.platform != "win32":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


class DirectSubprocessProvider:
    """Runs Nuke as a direct child process. Default provider for local dev."""

    def __init__(self, launch: HeadlessLaunch, *, env: Mapping[str, str]) -> None:
        self._launch = launch
        self._env = dict(env)
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self._manifest_paths: dict[str, str] = {}
        self._output_manifest_paths: dict[str, str] = {}

    @staticmethod
    def launch_gui(cmd: list[str], env: dict[str, str]) -> None:
        subprocess.Popen(cmd, env=env)  # noqa: S603

    @staticmethod
    def version_output(executable_path: str, env: Mapping[str, str]) -> str:
        """Return what `executable_path --version` prints, or an empty string if it fails."""
        # A file, not a pipe: a Nuke the launcher started would inherit a pipe and keep the read open.
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as output:
            try:
                process = subprocess.Popen(  # noqa: S603
                    [executable_path, "--version"],
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    env=dict(env),
                    start_new_session=True,
                )
            except OSError:
                return ""
            try:
                returncode = process.wait(timeout=_VERSION_PROBE_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                _kill_process_tree(process)
                return ""
            _kill_process_group(process)
            if returncode != 0:
                return ""
            output.seek(0)
            return output.read()

    def submit(self, manifest: JobManifest) -> str:
        self._launch.validate()
        handle = str(uuid.uuid4())
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8")
        tmp.write(manifest.to_json())
        tmp.close()
        self._manifest_paths[handle] = tmp.name
        out_manifest = tmp.name + ".out.json"
        self._output_manifest_paths[handle] = out_manifest
        process = subprocess.Popen(
            self._launch.command(tmp.name, out_manifest),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._env,
        )
        self._processes[handle] = process
        return handle

    def status(self, handle: str) -> JobStatus:
        code = self._processes[handle].poll()
        if code is None:
            return JobStatus.RUNNING
        return JobStatus.SUCCEEDED if code == 0 else JobStatus.FAILED

    def stream_logs(self, handle: str) -> Iterator[str]:
        # Mutually exclusive with result(): both consume stderr. Do not call result()
        # after streaming — the log field on the returned JobResult will be empty.
        process = self._processes[handle]
        assert process.stderr is not None
        for line in process.stderr:
            yield line.rstrip("\n")

    def _cleanup(self, handle: str) -> None:
        for paths in (self._manifest_paths, self._output_manifest_paths):
            p = paths.pop(handle, None)
            if p and os.path.exists(p):
                os.unlink(p)
        self._processes.pop(handle, None)

    def cancel(self, handle: str) -> None:
        process = self._processes[handle]
        process.terminate()
        deadline = time.monotonic() + _CANCEL_GRACE_SECONDS
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            time.sleep(0.1)
        else:
            process.kill()
            process.wait()
        self._cleanup(handle)

    def result(self, handle: str) -> JobResult:
        process = self._processes[handle]
        stdout_output, stderr_output = process.communicate()
        return_code = process.returncode
        status = JobStatus.SUCCEEDED if return_code == 0 else JobStatus.FAILED
        outputs: dict[str, str] = {}
        out_manifest_path = self._output_manifest_paths.get(handle, None)
        if out_manifest_path and os.path.exists(out_manifest_path):
            with open(out_manifest_path, encoding="utf-8") as f:
                outputs = json.load(f).get("outputs", {})
        log = [line for line in (stderr_output or "").splitlines() if line]
        self._cleanup(handle)
        return JobResult(
            handle=handle,
            status=status,
            return_code=return_code,
            outputs=outputs,
            log=log,
            stdout=[line for line in (stdout_output or "").splitlines() if line],
        )
