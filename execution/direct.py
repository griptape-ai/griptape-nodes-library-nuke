from __future__ import annotations

import atexit
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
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


class NukeVersionProbeError(Exception):
    """`--version` gave no output to read; the message says why without repeating the launcher's output."""


class _ProbeProcess:
    """A `--version` process and, on Windows, the job object that holds what it starts."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process
        self._job = _kill_on_close_job(process)

    def stop(self) -> None:
        if self._job is not None:
            _terminate_job(self._job)
        elif sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.process.pid)], capture_output=True, check=False)  # noqa: S607
        self.process.kill()
        self.process.wait()
        self.stop_leftovers()

    def stop_leftovers(self) -> None:
        if self._job is not None:
            _terminate_job(self._job)
        else:
            _kill_process_group(self.process)

    def close(self) -> None:
        job, self._job = self._job, None
        if job is not None:
            _close_job(job)


_live_probes: set[_ProbeProcess] = set()
_live_probes_lock = threading.Lock()


@atexit.register
def _stop_live_probes() -> None:
    # Probes wait on daemon threads, which the interpreter abandons at exit without stopping their processes.
    with _live_probes_lock:
        probes = list(_live_probes)
    for probe in probes:
        with contextlib.suppress(OSError):
            probe.stop()


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    # The group outlives its leader, so this also stops a Nuke that a launcher started and left running.
    # It reaches only processes still in the group: one that calls setsid() or setpgid() escapes it.
    if sys.platform != "win32":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


def _kill_on_close_job(process: subprocess.Popen[bytes]) -> int | None:
    """Put a Windows process in a job that ends it and its descendants, or return None if that fails."""
    # A process the probe starts before it joins the job escapes it; a launcher reaching that point that
    # fast is unlikely, and taskkill /T covers it on timeout.
    if sys.platform != "win32":
        return None
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in ("r", "w", "o", "rb", "wb", "ob")]

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    job_object_limit_kill_on_job_close = 0x2000
    job_object_extended_limit_information = 9
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = job_object_limit_kill_on_job_close
    if not (
        kernel32.SetInformationJobObject(
            job, job_object_extended_limit_information, ctypes.byref(limits), ctypes.sizeof(limits)
        )
        and kernel32.AssignProcessToJobObject(job, int(process._handle))  # noqa: SLF001
    ):
        kernel32.CloseHandle(job)
        return None
    return job


def _terminate_job(job: int) -> None:
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject(job, 1)


def _close_job(job: int) -> None:
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle(job)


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
        """Return what `executable_path --version` prints, raising NukeVersionProbeError if it fails."""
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
            except OSError as exc:
                raise NukeVersionProbeError(f"could not start: {exc.strerror or exc}") from exc
            probe = _ProbeProcess(process)
            with _live_probes_lock:
                _live_probes.add(probe)
            try:
                try:
                    returncode = process.wait(timeout=_VERSION_PROBE_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    probe.stop()
                    raise NukeVersionProbeError(
                        f"did not finish within {_VERSION_PROBE_TIMEOUT_SECONDS} seconds"
                    ) from None
                probe.stop_leftovers()
            finally:
                with _live_probes_lock:
                    _live_probes.discard(probe)
                probe.close()
            if returncode < 0:
                raise NukeVersionProbeError(f"was stopped by signal {-returncode}")
            if returncode != 0:
                raise NukeVersionProbeError(f"exited with code {returncode}")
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
