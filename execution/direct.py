from __future__ import annotations

import atexit
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
from collections import deque
from collections.abc import Iterator, Mapping
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING

from execution.provider import JobResult, JobStatus

if TYPE_CHECKING:
    from execution.installations import HeadlessLaunch
    from nuke_runner.manifest import JobManifest

_CANCEL_GRACE_SECONDS = 5
_MAX_DIAGNOSTIC_LINES = 100
_MAX_CAPTURE_LINE_LENGTH = 1024
_MAX_DIAGNOSTIC_LINE_LENGTH = 500
_STDERR_TAIL_LINES = 20
# A wrapper or launcher that ignores --version may start Nuke itself; do not wait on it for long.
_VERSION_PROBE_TIMEOUT_SECONDS = 10

# Inherited Qt plugins and Python settings can load extensions built for the engine's ABI
# into Nuke's bundled interpreter. Explicit overrides can reinstate these variables.
_STRIPPED_ENV_VARS = frozenset(
    ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONEXECUTABLE", "VIRTUAL_ENV")
)


def sanitize_nuke_launch_env(base_env: Mapping[str, str], overrides: Mapping[str, str]) -> dict[str, str]:
    return {**{key: value for key, value in base_env.items() if key not in _STRIPPED_ENV_VARS}, **overrides}


class NukeLaunchError(OSError):
    """A Nuke job could not be prepared or started."""


class _OutputManifestError(Exception):
    pass


@dataclass(frozen=True)
class _Completion:
    status: JobStatus
    outputs: dict[str, str]
    error: str | None = None


@dataclass
class _Job:
    process: subprocess.Popen[str]
    manifest_path: str
    output_manifest_path: str
    is_bake: bool


def _delete_manifests(*paths: str | None) -> None:
    for path in paths:
        if path is None:
            continue
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logging.getLogger(__name__).warning("Could not delete Nuke job manifest %r: %s", path, exc)


def _read_outputs(job: _Job) -> dict[str, str]:
    try:
        with open(job.output_manifest_path, encoding="utf-8") as manifest_file:
            manifest = json.load(manifest_file)
    except FileNotFoundError as exc:
        raise _OutputManifestError("Nuke runner did not write an output manifest.") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise _OutputManifestError("Nuke runner wrote an invalid output manifest.") from exc
    except OSError as exc:
        raise _OutputManifestError(f"Could not read Nuke runner output manifest: {exc}") from exc

    succeeded = manifest.get("succeeded") if isinstance(manifest, dict) else None
    if not isinstance(manifest, dict) or not isinstance(succeeded, bool):
        raise _OutputManifestError("Nuke output manifest must contain a boolean 'succeeded' value.")
    if not succeeded:
        raise _OutputManifestError("Nuke runner reported failure.")
    outputs = manifest.get("outputs")
    if not isinstance(outputs, dict) or any(not isinstance(path, str) for path in outputs.values()):
        raise _OutputManifestError("Nuke output manifest must contain an 'outputs' object with string paths.")
    if job.is_bake and not outputs.get("baked_script", "").strip():
        raise _OutputManifestError("Nuke bake runner did not confirm a saved copy.")
    return outputs


def _read_completion(job: _Job, return_code: int) -> _Completion:
    if return_code != 0:
        return _Completion(JobStatus.FAILED, {})
    try:
        return _Completion(JobStatus.SUCCEEDED, _read_outputs(job))
    except _OutputManifestError as exc:
        return _Completion(JobStatus.FAILED, {}, str(exc))


def _read_log_lines(pipe: IO[str]) -> Iterator[str]:
    while chunk := pipe.readline(_MAX_CAPTURE_LINE_LENGTH + 1):
        line = chunk[:_MAX_CAPTURE_LINE_LENGTH].removesuffix("\n")
        # Keep the diagnostic prefix of long lines and drain the rest in bounded chunks.
        while len(chunk) > _MAX_CAPTURE_LINE_LENGTH and not chunk.endswith("\n"):
            chunk = pipe.readline(_MAX_CAPTURE_LINE_LENGTH + 1)
        if line:
            yield line


@dataclass
class _CapturedLog:
    errors: deque[str]
    warnings: deque[str]
    regular: deque[str]
    tail: list[str]
    line_count: int


def _capture_log(pipe: IO[str], *, stderr: bool = False) -> _CapturedLog:
    errors: deque[str] = deque(maxlen=_MAX_DIAGNOSTIC_LINES)
    warnings: deque[str] = deque(maxlen=_MAX_DIAGNOSTIC_LINES)
    regular: deque[str] = deque(maxlen=_MAX_DIAGNOSTIC_LINES)
    tail: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)
    count = 0
    for line in _read_log_lines(pipe):
        count += 1
        if stderr:
            tail.append(line)
        if stderr and line.startswith(("ERROR:", "FATAL:")):
            errors.append(line)
        elif stderr and line.startswith("WARNING:"):
            warnings.append(line)
        else:
            regular.append(line)

    return _CapturedLog(errors, warnings, regular, list(tail), count)


def _select_diagnostics(stdout: _CapturedLog, stderr: _CapturedLog) -> tuple[list[str], list[tuple[int, str]], int]:
    total = stdout.line_count + stderr.line_count
    # The omission warning takes one event when the output exceeds the budget.
    remaining = _MAX_DIAGNOSTIC_LINES - (total > _MAX_DIAGNOSTIC_LINES)
    stderr_diagnostics: list[tuple[int, str]] = []
    for level, lines in (
        (logging.ERROR, stderr.errors),
        (logging.WARNING, stderr.warnings),
        (logging.INFO, stderr.regular),
    ):
        if not remaining:
            break
        selected = list(lines)[-remaining:]
        # Forward lower-severity groups first while keeping the order within each group.
        stderr_diagnostics[:0] = [(level, line[:_MAX_DIAGNOSTIC_LINE_LENGTH]) for line in selected]
        remaining -= len(selected)
    stdout_lines = list(stdout.regular)[-remaining:] if remaining else []
    stdout_diagnostics = [line[:_MAX_DIAGNOSTIC_LINE_LENGTH] for line in stdout_lines]
    omitted = total - len(stdout_diagnostics) - len(stderr_diagnostics)
    return stdout_diagnostics, stderr_diagnostics, omitted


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
        self._jobs: dict[str, _Job] = {}

    @staticmethod
    def launch_gui(cmd: list[str], env: dict[str, str]) -> None:
        try:
            subprocess.Popen(cmd, env=env)  # noqa: S603
        except OSError as exc:
            raise NukeLaunchError(str(exc)) from exc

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
        handle = str(uuid.uuid4())
        manifest_path = output_manifest_path = None
        try:
            try:
                with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as tmp:
                    manifest_path = tmp.name
                    tmp.write(manifest.to_json())
            except OSError as exc:
                raise NukeLaunchError(f"Could not write Nuke job manifest: {exc}") from exc
            output_manifest_path = manifest_path + ".out.json"
            command = self._launch.command(manifest_path, output_manifest_path)
            try:
                self._launch.validate()
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                    env=self._env,
                )
            except OSError as exc:
                raise NukeLaunchError(f"Could not start Nuke launcher {command[0]!r}: {exc}") from exc
            self._jobs[handle] = _Job(process, manifest_path, output_manifest_path, bool(manifest.bake_output_path))
        finally:
            if handle not in self._jobs:
                _delete_manifests(manifest_path, output_manifest_path)
        return handle

    def status(self, handle: str) -> JobStatus:
        """Return a provisional status; only result() waits for both log pipes to reach EOF."""
        job = self._jobs[handle]
        code = job.process.poll()
        return JobStatus.RUNNING if code is None else _read_completion(job, code).status

    def stream_logs(self, handle: str) -> Iterator[str]:
        # Streaming consumes stderr, so result() can only include unread lines.
        stderr = self._jobs[handle].process.stderr
        assert stderr is not None
        yield from _read_log_lines(stderr)

    def _cleanup(self, handle: str) -> None:
        job = self._jobs.pop(handle)
        try:
            for pipe in (job.process.stdout, job.process.stderr):
                if pipe is None:
                    continue
                try:
                    pipe.close()
                except OSError as exc:
                    logging.getLogger(__name__).warning("Could not close Nuke log pipe: %s", exc)
        finally:
            _delete_manifests(job.manifest_path, job.output_manifest_path)

    def cancel(self, handle: str) -> None:
        process = self._jobs[handle].process
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=_CANCEL_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        finally:
            if process.returncode is not None:
                self._cleanup(handle)

    def result(self, handle: str) -> JobResult:
        job = self._jobs[handle]
        process = job.process
        with ThreadPoolExecutor(max_workers=2) as readers:
            try:
                assert process.stdout is not None and process.stderr is not None
                stdout_capture = readers.submit(_capture_log, process.stdout)
                stderr_capture = readers.submit(_capture_log, process.stderr, stderr=True)
                finished, _ = wait((stdout_capture, stderr_capture), return_when=FIRST_EXCEPTION)
                for capture in finished:
                    capture.result()
                stdout = stdout_capture.result()
                stderr = stderr_capture.result()
                return_code = process.wait()
                completion = _read_completion(job, return_code)
                stdout_diagnostics, stderr_diagnostics, omitted = _select_diagnostics(stdout, stderr)
                return JobResult(
                    handle=handle,
                    status=completion.status,
                    return_code=return_code,
                    outputs=completion.outputs,
                    stderr_tail=stderr.tail,
                    completion_error=completion.error,
                    stdout_diagnostics=stdout_diagnostics,
                    stderr_diagnostics=stderr_diagnostics,
                    omitted_log_lines=omitted,
                )
            finally:
                if process.returncode is None:
                    self.cancel(handle)
                else:
                    self._cleanup(handle)
