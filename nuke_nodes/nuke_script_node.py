from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import hashlib
import json
import logging
import os
import pathlib
import shutil
import stat
import tempfile
import threading
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.common.macro_parser.exceptions import MacroSyntaxError
from griptape_nodes.common.sequences.models import Sequence, SequenceEntry
from griptape_nodes.exe_types.core_types import (
    NodeMessageResult,
    Parameter,
    ParameterGroup,
    ParameterMessage,
    ParameterMode,
)
from griptape_nodes.exe_types.node_types import NodeDependencies, SuccessFailureNode, VariableAccess, VariableReference
from griptape_nodes.exe_types.param_types.parameter_button import ParameterButton
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.exe_types.variable_resolver import VariableResolver
from griptape_nodes.files.file import File, FileLoadError, FileWriteError
from griptape_nodes.files.path_utils import normalize_path_for_platform
from griptape_nodes.files.project_file import ProjectFileDestination
from griptape_nodes.retained_mode.events.config_events import GetConfigValueRequest, GetConfigValueResultSuccess
from griptape_nodes.retained_mode.events.os_events import (
    DeleteFileRequest,
    DeletionBehavior,
    MakeDirectoryRequest,
    ScanSequencesRequest,
    ScanSequencesResultSuccess,
    WriteFileRequest,
    WriteFileResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import GetPathForMacroRequest, GetPathForMacroResultSuccess
from griptape_nodes.retained_mode.events.secrets_events import GetSecretValueRequest, GetSecretValueResultSuccess
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes
from griptape_nodes.retained_mode.variable_types import VariableScope
from griptape_nodes.traits.button import Button, ButtonDetailsMessagePayload, ButtonState
from griptape_nodes.traits.file_system_picker import FileSystemPicker
from griptape_nodes.traits.options import Options
from griptape_nodes.traits.slider import Slider

from execution.direct import DirectSubprocessProvider, NukeLaunchError, NukeVersionProbeError, sanitize_nuke_launch_env
from execution.installations import (
    HeadlessLaunch,
    NukeInstallation,
    NukeInstallationConfigError,
    find_installation,
    list_configured_installations,
    merged_installations,
    parse_nuke_version_output,
    resolve_headless_launch,
    validate_executable_path,
)
from execution.provider import JobResult, JobStatus
from nuke_host_api.value_types import nuke_frame_pattern
from nuke_nodes.script_path import (
    ScriptPathResolution,
    describe_failure,
    library_dir,
    resolve_script_path,
    workflow_anchor_dir,
)
from nuke_plugin.installer import get_plugin_path
from nuke_runner.manifest import JobManifest, KnobOverride, ManifestInput, ManifestOutput
from script_parser.annotation import ExposedKnob, GriptapeAnnotation
from script_parser.knob_type_map import griptape_type_for_knob, resolve_exposed_knob_type
from script_parser.sidecar import SidecarSnapshot, read_sidecar_snapshot

_RUNNER_SCRIPT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "nuke_runner", "runner.py"))
_BAKE_RUNNER_SCRIPT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "nuke_runner", "baker.py"))

_DEFAULT_FRAME = 1001
_SEQUENCE_OUTPUT_FRAME_PATTERN = "frame_####.png"
_NODE_OUTPUT_SITUATION = "save_node_output"
_FOUNDRY_LICENSE_VAR = "foundry_LICENSE"
_FAILURE_LOG_LINES = 5
_FAILURE_LOG_LINE_LENGTH = 500

_NO_ANNOTATIONS_WARNING = (
    "This node has no inputs or outputs. Click Open in Nuke to annotate the script, then click Refresh UI."
)
_STALE_ANNOTATIONS_WARNING = (
    "The Nuke script has changed since it was annotated. "
    "Click Open in Nuke to review and update the annotations, then click Refresh UI."
)

_logger = logging.getLogger("griptape_nodes.nuke")

# Library settings, read with GetConfigValueRequest.
# Extra plugin/gizmo directories put on NUKE_PATH for every Nuke launch.
_NUKE_PATH_SETTING = "nuke.nuke_path"
# Env vars passed to every Nuke launch; the selected installation's env_overrides win on conflict.
_ENV_SETTING = "nuke.env"
# Fallback Nuke binary when neither the nuke_executable parameter nor an installation is set.
_EXECUTABLE_SETTING = "nuke.executable"

_VERSION_NEEDED = "Open in Nuke needs it to choose the Griptape Annotator build."

_TEMP_SUFFIX: dict[str, str] = {
    "ThreeDUrlArtifact": ".obj",
    "GLTFUrlArtifact": ".glb",
    "VideoUrlArtifact": ".mp4",
}


class _SidecarState(NamedTuple):
    annotations: list[GriptapeAnnotation]
    expose_knobs: list[ExposedKnob]
    error: str | None = None
    knob_schema: dict[str, dict] | None = None


class _RenderPublicationError(RuntimeError):
    pass


def _normalise_license_key(env: Mapping[str, str]) -> dict[str, str]:
    return {
        _FOUNDRY_LICENSE_VAR if key.upper() == _FOUNDRY_LICENSE_VAR.upper() else key: value
        for key, value in env.items()
    }


_ProbeKey = tuple[str, str, int, str]


def _nuke_major_key(executable_path: str, env: Mapping[str, str]) -> _ProbeKey:
    # The invoked path as well as the target: a launcher can pick a Nuke from the name it is run as.
    # A digest rather than the env itself, which carries the Foundry licence.
    env_digest = hashlib.sha256(json.dumps(sorted(env.items())).encode()).hexdigest()
    return (
        os.path.abspath(executable_path),
        os.path.realpath(executable_path),
        os.stat(executable_path).st_mtime_ns,
        env_digest,
    )


class _ProbeAnswer(NamedTuple):
    nuke_major: int = 0
    error: str = ""


def _probe_nuke_major(executable_path: str, env: Mapping[str, str]) -> _ProbeAnswer:
    try:
        output = DirectSubprocessProvider.version_output(executable_path, env)
    except NukeVersionProbeError as exc:
        return _ProbeAnswer(error=f"`{executable_path} --version` {exc}. {_VERSION_NEEDED}")
    except Exception as exc:
        _logger.exception("Open in Nuke failed for %s", executable_path)
        return _ProbeAnswer(error=f"Open in Nuke failed: {exc}")
    nuke_major = parse_nuke_version_output(output)
    if not nuke_major:
        return _ProbeAnswer(
            error=(
                f"`{executable_path} --version` printed no Nuke version line. {_VERSION_NEEDED} "
                "Check that the executable runs Nuke 10 to 30."
            )
        )
    return _ProbeAnswer(nuke_major)


class _PendingProbe(NamedTuple):
    thread: threading.Thread
    on_answer: list[Callable[[_ProbeAnswer], object]]


class _VersionProbes:
    """Nuke majors reported by `--version`, with one probe in flight per key however many clicks wait on it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._majors: dict[_ProbeKey, int] = {}
        self._pending: dict[_ProbeKey, _PendingProbe] = {}

    def cached(self, key: _ProbeKey) -> int:
        with self._lock:
            return self._majors.get(key, 0)

    def ask(
        self,
        key: _ProbeKey,
        executable_path: str,
        env: Mapping[str, str],
        on_answer: Callable[[_ProbeAnswer], object],
    ) -> threading.Thread:
        """Call on_answer from a probe thread once `--version` answers, and return that thread."""
        with self._lock:
            pending = self._pending.get(key)
            if pending is None:
                waiting: list[Callable[[_ProbeAnswer], object]] = []
                thread = threading.Thread(
                    target=self._probe,
                    args=(key, waiting, executable_path, env),
                    name="nuke-version-probe",
                    daemon=True,
                )
                # Before publishing it, so a thread that cannot start leaves no click waiting on it.
                thread.start()
                pending = self._pending[key] = _PendingProbe(thread, waiting)
            pending.on_answer.append(on_answer)
        return pending.thread

    def forget(self) -> None:
        # A probe already running still answers its clicks, but no longer fills the cache.
        with self._lock:
            self._majors.clear()
            self._pending.clear()

    def _probe(
        self,
        key: _ProbeKey,
        waiting: list[Callable[[_ProbeAnswer], object]],
        executable_path: str,
        env: Mapping[str, str],
    ) -> None:
        answer = _probe_nuke_major(executable_path, env)
        with self._lock:
            pending = self._pending.get(key)
            if pending is not None and pending.on_answer is waiting:
                del self._pending[key]
                if answer.nuke_major:
                    self._majors[key] = answer.nuke_major
        for on_answer in waiting:
            try:
                on_answer(answer)
            except Exception:
                _logger.exception("Open in Nuke could not finish for %s", executable_path)


# Probing `--version` starts a process, so a version is reused until the executable or its environment
# changes, or Refresh UI clears it for a launcher that now starts a different Nuke.
_version_probes = _VersionProbes()


class _ProbeButton(Button):
    """A button whose loading state lasts only for the engine's own probe, so saved and pasted copies start normal."""

    def to_state(self) -> dict[str, Any]:
        state = super().to_state()
        if state["state"] == "loading":
            state["state"] = "normal"
        return state


class _AnnotatorLaunch(NamedTuple):
    executable_path: str
    script_path: str
    env: dict[str, str]
    nuke_path_dirs: list[str]
    overrides: list[KnobOverride]


class _NukeLaunchTarget(NamedTuple):
    executable_path: str
    installation: NukeInstallation | None = None

    def prepare_headless(self, runner_script: str) -> HeadlessLaunch:
        launch = resolve_headless_launch(self.executable_path, runner_script, self.installation)
        launch.validate()
        return launch


class SequencePathAndRange(NamedTuple):
    """A frame sequence as a Nuke-readable path plus its inclusive frame range."""

    path: str
    first: int
    last: int


def _get_config_value(category_and_key: str) -> Any:
    """Return an engine setting, or None when it is unset."""
    result = GriptapeNodes.handle_request(GetConfigValueRequest(category_and_key=category_and_key))
    if isinstance(result, GetConfigValueResultSuccess) and result.succeeded():
        return result.value
    return None


def _resolve_macro_dir(directory: str) -> str:
    """Expand a macro-form sequence directory; a plain path is returned untouched."""
    # Sequence.directory is documented as "Absolute directory the sequence was scanned
    # from", but ScanSequencesRequest promises macro-preserving paths and the request
    # contract is what holds -- scan.py builds Sequence with the caller's original
    # directory, so a ScanSequence node upstream yields "{inputs}/probe".
    if "{" not in directory:
        return directory
    try:
        macro = ParsedMacro(directory)
    except MacroSyntaxError:
        return directory
    result = GriptapeNodes.handle_request(GetPathForMacroRequest(parsed_macro=macro, variables={}))
    if result.succeeded() and isinstance(result, GetPathForMacroResultSuccess):
        return str(result.absolute_path)
    return directory


def _reject_unusable_sequence(param_name: str, value: Sequence) -> None:
    """Raise when a Sequence carries no frames, rather than handing Nuke a bad path."""
    # The standard library's ScanSequence node synthesises an empty result as
    # Sequence(first=0, last=-1, pattern="", directory=""), which would otherwise format
    # to the path "/" -- a path Nuke accepts and then renders black frames from.
    if value.pattern and value.first <= value.last:
        return
    raise ValueError(
        f"Input {param_name!r} received a sequence with no frames "
        f"(range {value.first} to {value.last}). Check the upstream scan: the pattern "
        "matched nothing on disk."
    )


def _sequence_to_path_and_range(value: Any, param_name: str = "") -> SequencePathAndRange | None:
    """Return the Nuke path and frame range when value is an engine Sequence, else None."""
    if not isinstance(value, Sequence):
        return None
    _reject_unusable_sequence(param_name, value)
    filename = nuke_frame_pattern(value.pattern, value.padding)
    path = f"{_resolve_macro_dir(value.directory)}/{filename}".replace("\\", "/")
    return SequencePathAndRange(path, value.first, value.last)


def _parse_frame(value: int | str | None) -> int:
    if value is None or value == "":
        return _DEFAULT_FRAME
    return int(value)


def _warn_if_outside_render_range(
    param_name: str, sequence: SequencePathAndRange, frame_start: int, frame_end: int
) -> None:
    """Warn when no frame of an input sequence falls inside the render range."""
    if sequence.first <= frame_end and sequence.last >= frame_start:
        return
    logging.getLogger(__name__).warning(
        "Input sequence %r covers frames %d-%d but the render range is %d-%d; no input frame falls inside the render.",
        param_name,
        sequence.first,
        sequence.last,
        frame_start,
        frame_end,
    )


def _path_to_artifact(gt_type: str, path: str) -> Any:
    """Convert a runner output file path to the appropriate Griptape artifact."""
    if gt_type in {"ThreeDUrlArtifact", "GLTFUrlArtifact"}:
        if not isinstance(path, str):
            raise TypeError(f"Expected str path for {gt_type!r}, got {type(path).__name__!r}: {path!r}")
        suffix = pathlib.Path(path).suffix.lower() or ".glb"
        if suffix not in {".glb", ".gltf"}:
            raise ValueError(
                f"3D output {gt_type!r} requires a .glb or .gltf file; got {suffix!r}. "
                "Configure Nuke's Write node to export GLB directly."
            )
        file_bytes = File(path).read_bytes()
        saved = ProjectFileDestination.from_situation(
            filename=f"model{suffix}", situation="save_node_output"
        ).write_bytes(file_bytes)
        try:
            from griptape_nodes_library.three_d.three_d_artifact import (  # pyright: ignore[reportMissingImports]
                ThreeDUrlArtifact,  # noqa: PLC0415
            )
        except ImportError:
            return saved.location
        return ThreeDUrlArtifact(value=saved.location)
    if gt_type == "VideoUrlArtifact":
        if not isinstance(path, str):
            raise TypeError(f"Expected str path for {gt_type!r}, got {type(path).__name__!r}: {path!r}")
        file_bytes = File(path).read_bytes()
        suffix = pathlib.Path(path).suffix or ".mp4"
        saved = ProjectFileDestination.from_situation(
            filename=f"video{suffix}", situation="save_node_output"
        ).write_bytes(file_bytes)
        try:
            from griptape.artifacts import VideoUrlArtifact  # noqa: PLC0415

            return VideoUrlArtifact(value=saved.location)
        except ImportError:
            return saved.location
    if not isinstance(path, str):
        raise TypeError(f"Expected str path for {gt_type!r}, got {type(path).__name__!r}: {path!r}")
    file_bytes = File(path).read_bytes()
    suffix = pathlib.Path(path).suffix or ".png"
    saved = ProjectFileDestination.from_situation(filename=f"image{suffix}", situation="save_node_output").write_bytes(
        file_bytes
    )
    try:
        from griptape.artifacts import ImageUrlArtifact  # noqa: PLC0415

        return ImageUrlArtifact(value=saved.location)
    except ImportError:
        return saved.location


def _coerce_knob_value(v: Any) -> float | int | str:
    """Coerce a parameter value to a type Nuke's knob.setValue() accepts."""
    if isinstance(v, bool):
        return int(v)  # Bool_Knob.setValue(0/1) is reliable; str("True") is not
    s = str(v)
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


# Startup script run inside Nuke GUI via `nuke -p`. Opens the .nk file and applies
# knob overrides before the artist sees the session.
_OPEN_IN_NUKE_STARTUP_TEMPLATE = """\
import json
import sys
import nuke

nuke.scriptOpen({script_path})
try:
    with open({manifest_path}, encoding="utf-8") as f:
        data = json.load(f)
except Exception as exc:
    print("Griptape open-in-nuke: could not load overrides: " + str(exc), file=sys.stderr)
    data = {{}}
for o in data.get("knob_overrides", []):
    node = nuke.toNode(o["node"])
    if node is None:
        print("Griptape open-in-nuke: node " + repr(o["node"]) + " not found", file=sys.stderr)
        continue
    try:
        node[o["knob"]].setValue(o["value"])
    except Exception as exc:
        print("Griptape open-in-nuke: " + o["node"] + "." + o["knob"] + ": " + str(exc), file=sys.stderr)
"""


def _start_headless_job(launch: HeadlessLaunch, manifest: JobManifest, *, env: dict[str, str]) -> JobResult:
    provider = DirectSubprocessProvider(launch, env=env)
    return provider.result(provider.submit(manifest))


def _headless_failure(
    result: JobResult,
    exit_message: str,
    log_lines: int,
    *,
    log_line_length: int | None = None,
    empty_log: str | None = None,
) -> str | None:
    if result.status is JobStatus.SUCCEEDED:
        return None
    if result.return_code != 0:
        details = exit_message.format(code=result.return_code)
    else:
        details = result.completion_error or "Nuke job failed."
    tail = result.stderr_tail[-log_lines:]
    if log_line_length is not None:
        tail = [line[-log_line_length:] for line in tail]
    if not tail and result.return_code != 0 and empty_log is not None:
        tail = [empty_log]
    return "\n".join([details, *tail])


def _build_open_in_nuke_launch(
    nuke_exe: str,
    script_path: str,
    overrides: list[KnobOverride],
) -> list[str]:
    """Build the GUI command and its startup script with knob overrides."""
    overrides_data = {"knob_overrides": [{"node": o.node, "knob": o.knob, "value": o.value} for o in overrides]}
    tmpdir = tempfile.mkdtemp(prefix="griptape_nuke_")
    atexit.register(shutil.rmtree, tmpdir, True)

    manifest_path = os.path.join(tmpdir, "overrides.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(overrides_data, f)

    startup_src = _OPEN_IN_NUKE_STARTUP_TEMPLATE.format(
        script_path=repr(script_path.replace("\\", "/")),
        manifest_path=repr(manifest_path.replace("\\", "/")),
    )
    startup_path = os.path.join(tmpdir, "startup.py")
    with open(startup_path, "w", encoding="utf-8") as f:
        f.write(startup_src)

    return [nuke_exe, "-p", startup_path]


class NukeScriptNode(SuccessFailureNode):
    """Runs a .nk script headlessly and surfaces annotated nodes as typed ports."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._dynamic_param_names: list[str] = []
        self._dynamic_group_names: list[str] = []
        self._version_probe: threading.Thread | None = None
        # Identifies the click waiting on a probe, so an answer for a deleted node or an older click is dropped.
        self._pending_click: object | None = None

        script_path_param = ParameterString(
            name="script_path",
            default_value="",
            display_name="Script Path (.nk)",
            allow_output=False,
            tooltip=(
                "Path to a .nk script. Supports project macros such as {workspace_dir} and "
                "{shot}. A template shipped inside a library should use {library_dir} rather "
                "than {workflow_dir}: {workflow_dir} tracks the library's folder only until the "
                "template is saved into the workspace, after which it points there instead."
            ),
        )
        script_path_param.add_trait(
            FileSystemPicker(allow_files=True, allow_directories=False, file_extensions=[".nk"])
        )
        self.add_parameter(script_path_param)
        self._annotation_warning = ParameterMessage(name="annotation_warning", variant="warning", value="", hide=True)
        self.add_node_element(self._annotation_warning)

        installation_error = ""
        try:
            installation_choices = [i.display_name for i in merged_installations(_get_config_value)]
        except NukeInstallationConfigError as exc:
            installation_error = str(exc)
            installation_choices = []
        except Exception:
            installation_choices = []
        if not installation_choices:
            installation_choices = ["(none configured)"]
        nuke_installation_param = Parameter(
            name="nuke_installation",
            type="str",
            default_value=installation_choices[0],
            display_name="Nuke Version",
            tooltip="Select a Nuke installation. Click 'Refresh UI' to repopulate from Engine Settings.",
            allow_output=False,
        )
        nuke_installation_param.add_trait(Options(choices=installation_choices))
        self.add_parameter(nuke_installation_param)
        self._installation_config_error = ParameterMessage(
            name="installation_config_error",
            variant="error",
            title="Nuke installation settings",
            value=installation_error,
            hide=not installation_error,
        )
        self.add_node_element(self._installation_config_error)

        self.add_parameter(
            Parameter(
                name="frame_start",
                type="int",
                default_value=_DEFAULT_FRAME,
                display_name="Frame Start",
                allow_output=False,
            )
        )
        self.add_parameter(
            Parameter(
                name="frame_end",
                type="int",
                default_value=_DEFAULT_FRAME,
                display_name="Frame End",
                allow_output=False,
            )
        )
        open_in_nuke_tooltip = (
            "Open Nuke with the Griptape Annotator panel loaded and current overrides pre-applied. "
            "Use the panel to mark I/O nodes and expose knobs, then save the .gt.json sidecar."
        )
        open_in_nuke = ParameterButton(name="open_in_nuke", tooltip=open_in_nuke_tooltip, allow_output=False)
        for trait in open_in_nuke.find_elements_by_type(Button):
            open_in_nuke.remove_trait(trait)
        open_in_nuke.add_trait(
            _ProbeButton(
                label="Open in Nuke",
                tooltip=open_in_nuke_tooltip,
                variant="secondary",
                full_width=True,
                loading_label="Checking Nuke version",
                on_click=self._open_in_nuke,
            )
        )
        self.add_parameter(open_in_nuke)
        self._open_in_nuke_error = ParameterMessage(
            name="open_in_nuke_error", variant="error", title="Open in Nuke", value="", hide=True
        )
        self.add_node_element(self._open_in_nuke_error)
        self.add_parameter(
            ParameterButton(
                name="refresh_ui",
                label="Refresh UI",
                tooltip="Re-read the .gt.json sidecar and rebuild exposed knob parameters.",
                variant="secondary",
                full_width=True,
                allow_output=False,
                on_click=self._on_refresh_ui,
            )
        )
        advanced_group = ParameterGroup(name="Advanced", collapsed=True)
        self.add_node_element(advanced_group)
        self.add_parameter(
            Parameter(
                name="nuke_executable",
                type="str",
                default_value="",
                display_name="Nuke Executable (override)",
                tooltip=(
                    "Absolute path to the Nuke executable for Open in Nuke, renders, and baked copies. "
                    "Leave blank to use Nuke Version, or nuke.executable if no version is selected."
                ),
                allow_output=False,
                parent_element_name="Advanced",
            )
        )
        baked_path_param = ParameterString(
            name="baked_script_path",
            default_value="",
            display_name="Baked Script Output Path",
            tooltip="Path where the baked .nk copy will be saved (all current values written into the knobs).",
            allow_input=False,
            allow_output=False,
        )
        baked_path_param.add_trait(FileSystemPicker(allow_files=True, allow_directories=False, file_extensions=[".nk"]))
        baked_path_param.parent_element_name = "Advanced"
        self.add_parameter(baked_path_param)
        save_baked_btn = ParameterButton(
            name="save_baked_copy",
            label="Save Baked Copy",
            tooltip="Write a copy of the .nk script with all current parameter values baked into the knobs.",
            variant="secondary",
            full_width=True,
            allow_output=False,
            on_click=self._save_baked_copy,
        )
        save_baked_btn.parent_element_name = "Advanced"
        self.add_parameter(save_baked_btn)
        self._create_status_parameters()

        # Pre-create ParameterGroups from the previous session so that
        # AddParameterToNodeRequest(parent_element_name=...) succeeds during workflow restore.
        # Placed after all static params so the node UI shows static params first.
        # self.metadata is populated by BaseNode.__init__ before we get here.
        for _group_name in (self.metadata or {}).get("_nuke_dynamic_groups", []):
            _group = ParameterGroup(name=_group_name)
            self.add_node_element(_group)
            self._dynamic_group_names.append(_group_name)

        if self._dynamic_group_names:
            self._move_status_to_bottom()

    # ------------------------------------------------------------------
    # Open in Nuke (with Griptape Annotator loaded)
    # ------------------------------------------------------------------

    def _open_in_nuke(
        self,
        button: Button,  # noqa: ARG002
        details: ButtonDetailsMessagePayload,  # noqa: ARG002
    ) -> NodeMessageResult:
        if self._pending_click is not None:
            return NodeMessageResult(
                success=False,
                details="Open in Nuke is still asking Nuke for its version. Nuke opens when it answers.",
                altered_workflow_state=False,
            )
        self._set_open_in_nuke_error("")
        resolution = self._resolve_script_path()
        if resolution.path is None or not os.path.exists(resolution.path):
            return NodeMessageResult(success=False, details=describe_failure(resolution))
        script_path = resolution.path
        try:
            target = self._resolve_gui_launch_target()
            validate_executable_path(target.executable_path)
        except (ValueError, OSError) as exc:
            return NodeMessageResult(success=False, details=str(exc), altered_workflow_state=False)

        launch = _AnnotatorLaunch(
            executable_path=target.executable_path,
            script_path=script_path,
            env=self._build_env(target.installation),
            nuke_path_dirs=list(_get_config_value(_NUKE_PATH_SETTING) or []),
            overrides=self._build_knob_overrides(self._load_annotations(script_path).expose_knobs),
        )
        key = _nuke_major_key(launch.executable_path, launch.env)
        nuke_major = _version_probes.cached(key)
        if nuke_major:
            return self._launch_annotator(launch, nuke_major)

        # Button clicks run on the engine's event loop, and the probe can take its full timeout.
        click = object()
        self._pending_click = click
        self._set_open_in_nuke_button_state("loading")
        try:
            self._version_probe = _version_probes.ask(
                key,
                launch.executable_path,
                launch.env,
                self._on_engine_loop(lambda answer: self._finish_open_in_nuke(click, launch, answer)),
            )
        except RuntimeError as exc:
            self._pending_click = None
            self._set_open_in_nuke_button_state("normal")
            return NodeMessageResult(success=False, details=f"Open in Nuke failed: {exc}", altered_workflow_state=False)
        return NodeMessageResult(
            success=True,
            details=(
                f"Asking `{target.executable_path} --version` for the Nuke version, "
                "then opening Nuke with the Griptape Annotator panel. "
                "Open it from Panels > Griptape Annotator, annotate your script, "
                "then save the .gt.json sidecar. "
                "Back in Griptape, click Refresh UI to pick up the changes."
            ),
            altered_workflow_state=False,
        )

    def _on_engine_loop(self, callback: Callable[[_ProbeAnswer], None]) -> Callable[[_ProbeAnswer], None]:
        """Return a thread-safe way to run callback on the engine's loop, where node state may change."""
        context = contextvars.copy_context()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return lambda answer: context.run(callback, answer)

        def run(answer: _ProbeAnswer) -> None:
            # The loop is closed once the engine shuts down, and there is no node left to update.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(callback, answer, context=context)

        return run

    def _finish_open_in_nuke(self, click: object, launch: _AnnotatorLaunch, answer: _ProbeAnswer) -> None:
        if self._pending_click is not click:
            return
        self._pending_click = None
        self._set_open_in_nuke_button_state("normal")
        error = answer.error
        if not error:
            try:
                result = self._launch_annotator(launch, answer.nuke_major)
            except Exception as exc:
                _logger.exception("Open in Nuke failed for %s", launch.executable_path)
                error = f"Open in Nuke failed: {exc}"
            else:
                error = "" if result.success else result.details
        self._set_open_in_nuke_error(error)
        # The engine sends element changes when a request finishes, and none is running now.
        self.emit_parameter_changes()

    def after_node_deleted(self) -> None:
        # Deleting the node or closing its workflow abandons a click still waiting on its probe.
        self._pending_click = None

    @staticmethod
    def _launch_annotator(launch: _AnnotatorLaunch, nuke_major: int) -> NodeMessageResult:
        env = dict(launch.env)
        nuke_path_dirs = launch.nuke_path_dirs
        try:
            plugin_path = get_plugin_path(nuke_major)
            plugin_path_str = str(plugin_path).replace("\\", "/")
            existing_nuke_path = env.get("NUKE_PATH", "")
            nuke_path_parts = (
                [plugin_path_str]
                + [d for d in nuke_path_dirs if d]
                + ([existing_nuke_path] if existing_nuke_path else [])
            )
            env["NUKE_PATH"] = os.pathsep.join(nuke_path_parts)
        except RuntimeError as exc:
            return NodeMessageResult(
                success=False, details=f"{exc}. Nuke was not opened.", altered_workflow_state=False
            )

        try:
            cmd = _build_open_in_nuke_launch(launch.executable_path, launch.script_path, launch.overrides)
            DirectSubprocessProvider.launch_gui(cmd, env)
        except OSError as exc:
            return NodeMessageResult(success=False, details=str(exc))

        return NodeMessageResult(
            success=True,
            details=(
                "Nuke is open with the Griptape Annotator panel. "
                "Open it from Panels > Griptape Annotator, annotate your script, "
                "then save the .gt.json sidecar. "
                "Back in Griptape, click Refresh UI to pick up the changes."
            ),
            altered_workflow_state=False,
        )

    def _set_open_in_nuke_button_state(self, state: ButtonState) -> None:
        button = self.get_parameter_by_name("open_in_nuke")
        if isinstance(button, ParameterButton) and button.state != state:
            button.state = state

    def _set_open_in_nuke_error(self, message: str) -> None:
        element = self._open_in_nuke_error
        if element.value != message:
            element.value = message
        hidden = not message
        if element.hide != hidden:
            element.hide = hidden

    # ------------------------------------------------------------------
    # Dynamic port management
    # ------------------------------------------------------------------

    def _on_refresh_ui(
        self,
        button: Button,  # noqa: ARG002
        details: ButtonDetailsMessagePayload,  # noqa: ARG002
    ) -> NodeMessageResult:
        _version_probes.forget()
        try:
            self._refresh_installation_choices()
        except NukeInstallationConfigError as exc:
            self._set_installation_config_error(str(exc))
            return NodeMessageResult(success=False, details=str(exc), altered_workflow_state=False)
        self._set_installation_config_error("")
        script_path = self._existing_script_path()
        if script_path is None:
            self._set_annotation_warning("")
            return NodeMessageResult(
                success=True, details="Installation choices refreshed.", altered_workflow_state=True
            )
        error = self._refresh_dynamic_ports(script_path)
        if error is not None:
            return NodeMessageResult(success=False, details=error, altered_workflow_state=False)
        return NodeMessageResult(success=True, details="UI refreshed.", altered_workflow_state=True)

    def _set_installation_config_error(self, message: str) -> None:
        element = self._installation_config_error
        if element.value != message:
            element.value = message
        hidden = not message
        if element.hide != hidden:
            element.hide = hidden

    def _refresh_installation_choices(self) -> None:
        choices = [i.display_name for i in merged_installations(_get_config_value)]
        if not choices:
            choices = ["(none configured)"]
        from griptape_nodes.exe_types.core_types import Trait

        param = self.get_parameter_by_name("nuke_installation")
        if param is None:
            return
        for trait in param.find_elements_by_type(Trait):
            if isinstance(trait, Options):
                trait.choices = choices
                break
        current = self.get_parameter_value("nuke_installation") or ""
        if current not in choices:
            self.set_parameter_value("nuke_installation", choices[0])

    def set_parameter_value(
        self,
        param_name: str,
        value: Any,
        *,
        initial_setup: bool = False,
        emit_change: bool = True,
        skip_before_value_set: bool = False,
    ) -> None:
        super().set_parameter_value(
            param_name,
            value,
            initial_setup=initial_setup,
            emit_change=emit_change,
            skip_before_value_set=skip_before_value_set,
        )
        if initial_setup and param_name == "script_path" and hasattr(self, "_annotation_warning"):
            # Saved parameters and connections are restored separately. Graph access for
            # flow variables must wait until restoration has finished.
            path = self._resolve_script_path_text(value, resolve_flow_variables=False).path
            self._load_annotations(path)

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        if parameter.name == "script_path":
            resolved = self._resolve_script_path_text(value).path
            if resolved is None:
                self._set_annotation_warning("")
            else:
                self._refresh_dynamic_ports(resolved)

    def _refresh_dynamic_ports(self, script_path: str) -> str | None:
        sidecar = self._load_annotations(script_path)
        if sidecar.error is not None:
            return sidecar.error
        try:
            parameters = self._dynamic_parameters(sidecar)
            group_names = list(dict.fromkeys(p.parent_element_name for p in parameters if p.parent_element_name))
            groups = [ParameterGroup(name=name) for name in group_names]
        except ValueError as exc:
            message = self._sidecar_error_message(script_path, exc)
            self._set_annotation_warning(message)
            return message

        old_names = {p.name for p in self.parameters if p.user_defined} | set(self._dynamic_param_names)
        for name in self._dynamic_group_names:
            self.remove_parameter_element_by_name(name)
        for name in sorted(old_names):
            self.remove_parameter_element_by_name(name)

        for group in groups:
            self.add_node_element(group)
        for parameter in parameters:
            self.add_parameter(parameter)
        self._dynamic_group_names[:] = group_names
        self._dynamic_param_names[:] = [p.name for p in parameters]
        self.metadata["_nuke_dynamic_groups"] = group_names
        self._move_status_to_bottom()
        return None

    def _dynamic_parameters(self, sidecar: _SidecarState) -> list[Parameter]:
        parameters = [self._annotation_parameter(ann) for ann in sidecar.annotations]
        names = {p.name for p in parameters}
        if len(names) != len(parameters):
            raise ValueError("Duplicate input or output names")
        for knob in sidecar.expose_knobs:
            if knob.param_name in names:
                raise ValueError(f"Duplicate port or control name: {knob.param_name}")
            parameters.append(self._exposed_knob_parameter(knob, sidecar.knob_schema))
            names.add(knob.param_name)
        # Apply BaseNode.add_parameter's whitespace rule before Refresh UI removes existing ports.
        for parameter in parameters:
            if any(char.isspace() for char in parameter.name):
                raise ValueError(f"Parameter name {parameter.name!r} contains whitespace")
        groups = {p.parent_element_name for p in parameters if p.parent_element_name}
        static_names = {p.name for p in self.parameters if not p.user_defined}
        static_names.update({"Advanced", "Status", "annotation_warning"})
        if collisions := (static_names & (names | groups)) | (groups & names):
            raise ValueError(f"Conflicting port or group names: {', '.join(sorted(collisions))}")
        return parameters

    @staticmethod
    def _annotation_parameter(ann: GriptapeAnnotation) -> Parameter:
        if ann.role == "input":
            return Parameter(
                name=ann.gt_name,
                type=ann.gt_type or "str",
                input_types=[
                    "str",
                    "ImageArtifact",
                    "ImageUrlArtifact",
                    "BlobArtifact",
                    "VideoUrlArtifact",
                    "Sequence",
                ],
                default_value="",
                display_name=ann.gt_label or ann.gt_name,
                tooltip=f"Input path for Nuke node {ann.node_name!r}",
                allow_output=False,
                user_defined=True,
            )
        name = ann.gt_name
        display_name = ann.gt_label or name
        if ann.gt_type in {"ThreeDUrlArtifact", "GLTFUrlArtifact"}:
            from griptape_nodes.exe_types.param_types.parameter_three_d import Parameter3D  # noqa: PLC0415

            param = Parameter3D(
                name=name,
                display_name=display_name,
                tooltip=f"3D geometry output from Nuke node {ann.node_name!r}",
                allow_input=False,
                allow_property=False,
                user_defined=True,
            )
            param.parent_element_name = "Outputs"
            return param

        output_type = "Sequence" if ann.gt_type in {"ImageSequenceArtifact", "Sequence"} else ann.gt_type or "str"
        return Parameter(
            name=name,
            type=output_type,
            output_type=output_type,
            default_value=None if output_type == "Sequence" else "",
            display_name=display_name,
            tooltip=f"Output from Nuke node {ann.node_name!r}",
            allow_input=False,
            allow_property=False,
            user_defined=True,
            parent_element_name="Outputs",
        )

    @staticmethod
    def _exposed_knob_parameter(knob: ExposedKnob, schema: dict[str, dict] | None) -> Parameter:
        knob_type = (
            griptape_type_for_knob(knob.knob_type)
            if knob.knob_type
            else resolve_exposed_knob_type(knob.target_node, knob.target_knob, schema)
        )
        parameter = Parameter(
            name=knob.param_name,
            type=knob_type,
            default_value=None if knob_type in {"float", "int"} else "",
            display_name=knob.target_knob,
            tooltip=f"Override for {knob.knob_ref}",
            allow_output=False,
            user_defined=True,
            parent_element_name=knob.target_node,
        )
        if knob_type == "float":
            parameter.add_trait(Slider(min_val=-10.0, max_val=10.0))
        return parameter

    def _move_status_to_bottom(self) -> None:
        if not hasattr(self, "status_component"):
            return
        status_group = self.status_component._status_group
        self.remove_node_element(status_group)
        self.add_node_element(status_group)

    @staticmethod
    def _sidecar_path(script_path: str) -> str:
        return os.path.splitext(script_path)[0] + ".gt.json"

    def _set_annotation_warning(self, message: str) -> None:
        if self._annotation_warning.value != message:
            self._annotation_warning.value = message
        hidden = not message
        if self._annotation_warning.hide != hidden:
            self._annotation_warning.hide = hidden

    def _load_annotations(self, script_path: str | None) -> _SidecarState:
        if script_path is None or not os.path.isfile(script_path):
            self._set_annotation_warning("")
            return _SidecarState([], [])

        sidecar_path = self._sidecar_path(script_path)
        snapshot = SidecarSnapshot([], [])
        error: OSError | ValueError | None = None
        try:
            snapshot = read_sidecar_snapshot(sidecar_path, script_path)
        except FileNotFoundError as exc:
            if exc.filename != sidecar_path:
                error = exc
        except (OSError, ValueError) as exc:
            error = exc

        if error is not None:
            message = self._sidecar_error_message(script_path, error)
            self._set_annotation_warning(message)
            return _SidecarState([], [], message)

        warnings = []
        if snapshot.is_stale:
            warnings.append(_STALE_ANNOTATIONS_WARNING)
        if not snapshot.annotations:
            warnings.append(_NO_ANNOTATIONS_WARNING)
        self._set_annotation_warning(" ".join(warnings))
        return _SidecarState(snapshot.annotations, snapshot.expose_knobs, knob_schema=snapshot.knob_schema)

    def _sidecar_error_message(self, script_path: str, error: Exception) -> str:
        return (
            f"Could not read Nuke sidecar {self._sidecar_path(script_path)}: {error}. "
            "Click Open in Nuke to repair the annotations, then click Refresh UI."
        )

    def refresh_annotation_warning_after_open(self) -> None:
        if VariableResolver.contains_variable_macro(self.get_parameter_value("script_path")):
            self._load_annotations(self._existing_script_path())

    def _port_mismatch(self, script_path: str, sidecar: _SidecarState) -> str | None:
        try:
            proposed = self._dynamic_parameters(sidecar)
        except ValueError as exc:
            return self._sidecar_error_message(script_path, exc)

        def signature(parameter: Parameter) -> tuple[str, str, frozenset[str], str | None, frozenset[ParameterMode]]:
            modes = frozenset(parameter.allowed_modes)
            inputs = frozenset(parameter.input_types) if ParameterMode.INPUT in modes else frozenset()
            output = parameter.output_type if ParameterMode.OUTPUT in modes else None
            return parameter.name, parameter.type, inputs, output, modes

        expected = {signature(p) for p in proposed}
        actual = {signature(p) for p in self.parameters if p.user_defined}
        if actual != expected:
            return "Nuke annotations do not match the node's ports and controls. Click Refresh UI before continuing."
        return None

    def get_node_dependencies(self) -> NodeDependencies | None:
        dependencies = super().get_node_dependencies()
        raw_path = self._get_raw_parameter_value("script_path")
        if not isinstance(raw_path, str) or not VariableResolver.contains_variable_macro(raw_path):
            return dependencies
        try:
            variables = ParsedMacro(raw_path).get_variables()
        except MacroSyntaxError:
            return dependencies
        if dependencies is None:
            dependencies = NodeDependencies()
        dependencies.variable_references.update(
            VariableReference(variable.name, VariableScope.HIERARCHICAL, VariableAccess.READ) for variable in variables
        )
        return dependencies

    # ------------------------------------------------------------------
    # Artifact / path resolution
    # ------------------------------------------------------------------

    def _resolve_script_path(self) -> ScriptPathResolution:
        """Resolve the Script Path parameter, expanding variables and macros and anchoring relative text."""
        return self._resolve_script_path_text(self.get_parameter_value("script_path"))

    def _resolve_script_path_text(self, raw: Any, *, resolve_flow_variables: bool = True) -> ScriptPathResolution:
        """Resolve arbitrary Script Path text the same way _resolve_script_path does."""
        if resolve_flow_variables and isinstance(raw, str) and VariableResolver.contains_variable_macro(raw):
            # Outside aprocess the engine leaves flow variables unsubstituted, and
            # GetPathForMacroRequest does not consult them. contains_variable_macro is
            # checked first so a plain path never touches the engine at all.
            variables = VariableResolver.get_variables_without_memoizing(self.engine, self.workflow, self.name)
            if variables:
                raw = VariableResolver.resolve_string(raw, variables, self.name)
        # anchor_dir/library_dir are passed uncalled: each reaches the engine, and only a
        # relative path, or one containing {library_dir}, needs one.
        return resolve_script_path(
            raw,
            anchor_dir=workflow_anchor_dir,
            library_dir=lambda: library_dir(type(self).__name__),
        )

    def _existing_script_path(self) -> str | None:
        """Return the resolved Script Path when it names a file that exists, else None."""
        resolution = self._resolve_script_path()
        if resolution.path is None or not os.path.exists(resolution.path):
            return None
        return resolution.path

    def _artifact_to_path(
        self,
        value: Any,
        name: str = "input",
        _cleanup: list[str] | None = None,
        situation: str = "save_temp_file",
    ) -> str:
        """Resolve a parameter value to a local file path Nuke can read."""
        sequence = _sequence_to_path_and_range(value, name)
        if sequence is not None:
            return sequence.path
        if isinstance(value, str):
            return value
        try:
            from griptape.artifacts import VideoUrlArtifact  # noqa: PLC0415

            _video_type: type = VideoUrlArtifact
        except ImportError:
            _video_type = type(None)
        val = getattr(value, "value", None)
        if isinstance(val, str):
            if val.startswith(("http://", "https://")):
                detected = os.path.splitext(val.split("?")[0])[-1]
                suffix = detected or (".mp4" if isinstance(value, _video_type) else ".png")
                _id = uuid.uuid4().hex[:8]
                # Download the remote asset into a project-managed file so Nuke can read it
                # by local path. UUID prefix avoids collisions when multiple nodes run in
                # parallel. final_file_path (not resolve()) is used because the framework may
                # rename the file under CREATE_NEW collision policy.
                dest = ProjectFileDestination.from_situation(f"{self.name}_{name}_{_id}{suffix}", situation)
                with urllib.request.urlopen(val, timeout=30) as response:  # noqa: S310
                    tmp_path = self._write_scratch_file(str(dest.resolve()), response.read())
                if _cleanup is not None:
                    _cleanup.append(tmp_path)
                return tmp_path
            if "{" in val:
                try:
                    macro = ParsedMacro(val)
                except MacroSyntaxError:
                    macro = None
                if macro is not None:
                    result = GriptapeNodes.handle_request(GetPathForMacroRequest(parsed_macro=macro, variables={}))
                    if result.succeeded() and isinstance(result, GetPathForMacroResultSuccess):
                        return str(result.absolute_path)
            return val
        if isinstance(val, bytes):
            _id = uuid.uuid4().hex[:8]
            # Materialise raw bytes (e.g. BlobArtifact image data) to a file Nuke can open.
            # Same UUID + situation strategy as the URL branch above.
            dest = ProjectFileDestination.from_situation(f"{self.name}_{name}_{_id}.png", situation)
            tmp_path = self._write_scratch_file(str(dest.resolve()), val)
            if _cleanup is not None:
                _cleanup.append(tmp_path)
            return tmp_path
        return str(value)

    def _write_scratch_file(self, path: str, content: bytes) -> str:
        """Write content and return the canonical path actually written.

        The framework may rename the file (e.g. foo_1.png) under a CREATE_NEW collision
        policy, so callers must use final_file_path rather than the path they passed in.
        """
        result = GriptapeNodes.handle_request(WriteFileRequest(file_path=path, content=content))
        if not (result.succeeded() and isinstance(result, WriteFileResultSuccess)):
            raise RuntimeError(f"Failed to write scratch file: {path}")
        return result.final_file_path

    def _build_env(self, installation: NukeInstallation | None) -> dict[str, str]:
        global_env: dict[str, str] = _get_config_value(_ENV_SETTING) or {}
        install_env = installation.env_overrides if installation else {}
        inherited = os.environ.copy()
        if os.name == "nt":
            inherited = _normalise_license_key(inherited)
            global_env = _normalise_license_key(global_env)
            install_env = _normalise_license_key(install_env)
        env = sanitize_nuke_launch_env(inherited, {**global_env, **install_env})
        if _FOUNDRY_LICENSE_VAR not in env:
            result = GriptapeNodes.handle_request(
                GetSecretValueRequest(key=_FOUNDRY_LICENSE_VAR.upper(), should_error_on_not_found=False)
            )
            if result.succeeded() and isinstance(result, GetSecretValueResultSuccess):
                value = result.value
                if isinstance(value, str) and value:
                    env[_FOUNDRY_LICENSE_VAR] = value
        return env

    def _prepare_headless(self, target: _NukeLaunchTarget, runner: str) -> tuple[HeadlessLaunch, dict[str, str]]:
        launch = target.prepare_headless(runner)
        env = self._build_env(target.installation)
        nuke_path_dirs: list[str] = _get_config_value(_NUKE_PATH_SETTING) or []
        if nuke_path_dirs:
            env["NUKE_PATH"] = os.pathsep.join(nuke_path_dirs)
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        return launch, env

    def _resolve_gui_launch_target(self) -> _NukeLaunchTarget:
        target = self._resolve_launch_target()
        installation = target.installation
        if installation is not None and not target.executable_path and installation.uses_headless_wrapper:
            return target._replace(executable_path=_get_config_value(_EXECUTABLE_SETTING) or "")
        return target

    def _resolve_launch_target(self) -> _NukeLaunchTarget:
        override = self.get_parameter_value("nuke_executable")
        if override:
            return _NukeLaunchTarget(str(override))

        selected = str(self.get_parameter_value("nuke_installation") or "")
        if selected and selected != "(none configured)":
            installation = find_installation(selected, _get_config_value)
            if installation is not None:
                return _NukeLaunchTarget(installation.executable_path, installation)
        else:
            # An invalid list can leave new nodes without a selection.
            list_configured_installations(_get_config_value)
        return _NukeLaunchTarget(_get_config_value(_EXECUTABLE_SETTING) or "")

    # ------------------------------------------------------------------
    # Validation and execution
    # ------------------------------------------------------------------

    def validate_before_node_run(self) -> list[Exception] | None:
        errors: list[Exception] = []

        resolution = self._resolve_script_path()
        if not resolution.raw_text:
            errors.append(ValueError("script_path is required"))
        elif resolution.path is None:
            errors.append(ValueError(describe_failure(resolution)))
        elif not os.path.exists(resolution.path):
            errors.append(FileNotFoundError(describe_failure(resolution)))

        try:
            target = self._resolve_launch_target()
            target.prepare_headless(_RUNNER_SCRIPT)
        except (ValueError, OSError, NotImplementedError) as exc:
            errors.append(exc)

        return errors or None

    def _resolve_node_output_path(self, param_name: str, suffix: str) -> str:
        """Resolve where the node-output situation puts this parameter's file, without writing it.

        The default project template's version slot is required and only a write fills it,
        so it is pinned to the first version: a rerun renders over the same path. The node
        gets its own directory so no other node's outputs can share a name with these.
        """
        dest = ProjectFileDestination.from_situation(
            f"{param_name}{suffix}", _NODE_OUTPUT_SITUATION, sub_dirs=self.name, _index=1
        )
        return str(dest.resolve()).replace("\\", "/")

    def _resolve_sequence_output_path(self, param_name: str) -> str:
        """Resolve the frame pattern a sequence output renders into.

        The frames go in a directory named after the file a single-file output of the same
        parameter would get, e.g. ``{outputs}/images/Node/frames_v001/frame_####.png``.
        """
        stem, _ = os.path.splitext(self._resolve_node_output_path(param_name, ".png"))
        return f"{stem}/{_SEQUENCE_OUTPUT_FRAME_PATTERN}"

    def _build_knob_overrides(self, expose_knobs: list[ExposedKnob]) -> list[KnobOverride]:
        """Collect the exposed-knob values the run should override."""
        overrides: list[KnobOverride] = []
        for ek in expose_knobs:
            raw = self.get_parameter_value(ek.param_name)
            if raw not in (None, ""):
                overrides.append(KnobOverride(node=ek.target_node, knob=ek.target_knob, value=_coerce_knob_value(raw)))
        return overrides

    def _save_baked_copy(
        self,
        button: Button,  # noqa: ARG002
        details: ButtonDetailsMessagePayload,  # noqa: ARG002
    ) -> NodeMessageResult:
        resolution = self._resolve_script_path()
        script_path = resolution.path
        baked_path = (self.get_parameter_value("baked_script_path") or "").strip()

        if script_path is None or not os.path.exists(script_path):
            return NodeMessageResult(success=False, details=describe_failure(resolution), altered_workflow_state=False)
        sidecar = self._load_annotations(script_path)
        if error := sidecar.error or self._port_mismatch(script_path, sidecar):
            return NodeMessageResult(success=False, details=error, altered_workflow_state=False)
        if not baked_path:
            return NodeMessageResult(
                success=False, details="Set 'Baked Script Output Path' first.", altered_workflow_state=False
            )

        try:
            target = self._resolve_launch_target()
            launch, env = self._prepare_headless(target, _BAKE_RUNNER_SCRIPT)
        except (ValueError, OSError, NotImplementedError) as exc:
            return NodeMessageResult(success=False, details=str(exc), altered_workflow_state=False)

        inputs: dict[str, ManifestInput] = {}
        for ann in sidecar.annotations:
            if ann.role == "input":
                raw = self.get_parameter_value(ann.gt_name) or ""
                if raw:
                    sequence = _sequence_to_path_and_range(raw, ann.gt_name)
                    if sequence is not None:
                        inputs[ann.gt_name] = ManifestInput(
                            path=sequence.path, node=ann.node_name, first=sequence.first, last=sequence.last
                        )
                        continue
                    # Paths are baked as absolute references into the .nk copy, so they must
                    # outlive this call. Persist them as node outputs, not temp files.
                    inputs[ann.gt_name] = ManifestInput(
                        path=self._artifact_to_path(raw, name=ann.gt_name, situation="save_node_output"),
                        node=ann.node_name,
                    )

        outputs: dict[str, ManifestOutput] = {}
        for ann in sidecar.annotations:
            if ann.role == "input":
                continue
            # A bake only rewrites knobs, so unlike process() it resolves the destination
            # without pre-creating a placeholder file: nothing renders into it here.
            # ImageSequenceArtifact: backward-compat for sidecars annotated before engine 0.93
            if ann.gt_type in ("ImageSequenceArtifact", "Sequence"):
                outputs[ann.gt_name] = ManifestOutput(
                    path=self._resolve_sequence_output_path(ann.gt_name),
                    node=ann.node_name,
                    type="Sequence",
                )
            else:
                outputs[ann.gt_name] = ManifestOutput(
                    path=self._resolve_node_output_path(ann.gt_name, _TEMP_SUFFIX.get(ann.gt_type or "", ".png")),
                    node=ann.node_name,
                    type=ann.gt_type or "ImageArtifact",
                )

        knob_overrides = self._build_knob_overrides(sidecar.expose_knobs)

        manifest = JobManifest(
            script=str(script_path),
            inputs=inputs,
            outputs=outputs,
            knob_overrides=knob_overrides,
            bake_output_path=baked_path,
        )
        try:
            result = _start_headless_job(launch, manifest, env=env)
        except NukeLaunchError as exc:
            return NodeMessageResult(success=False, details=str(exc), altered_workflow_state=False)

        if failure := _headless_failure(result, "Bake failed (exit {code}):", 10, empty_log="(no output)"):
            return NodeMessageResult(success=False, details=failure, altered_workflow_state=False)

        reported_path = result.outputs.get("baked_script")
        expected_path = manifest.bake_output_path
        if not reported_path or not self._same_output_path(reported_path, expected_path):
            return NodeMessageResult(
                success=False,
                details=f"Bake failed: Nuke reported a different destination ({reported_path!r}). Expected {expected_path}.",
                altered_workflow_state=False,
            )
        if not self._is_nonempty_file(expected_path):
            return NodeMessageResult(
                success=False,
                details=f"Bake failed: Nuke did not produce a nonempty file at {expected_path}.",
                altered_workflow_state=False,
            )
        return NodeMessageResult(
            success=True,
            details=f"Baked copy saved to:\n{baked_path}",
            altered_workflow_state=False,
        )

    @staticmethod
    def _is_nonempty_file(path: str) -> bool:
        try:
            info = os.stat(normalize_path_for_platform(pathlib.Path(path)))
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_size > 0

    @staticmethod
    def _same_output_path(reported: str, assigned: str) -> bool:
        try:
            reported_path = normalize_path_for_platform(pathlib.Path(reported))
            assigned_path = normalize_path_for_platform(pathlib.Path(assigned))
        except (OSError, ValueError):
            return False
        return os.path.normcase(reported_path) == os.path.normcase(assigned_path)

    @staticmethod
    def _scan_sequence(path: str, first: int, last: int) -> Sequence | None:
        result = GriptapeNodes.handle_request(ScanSequencesRequest(path=path, start_number=first, end_number=last))
        if result.failed():
            _logger.warning("Could not scan Nuke sequence %s: %s", path, result.result_details)
            return None
        if not isinstance(result, ScanSequencesResultSuccess) or len(result.sequences) != 1:
            return None
        sequence = result.sequences[0]
        if len(sequence.present_numbers) != last - first + 1:
            return None
        requested = set(range(first, last + 1))
        if sequence.present_numbers != requested or {entry.number for entry in sequence.entries} != requested:
            return None
        return sequence

    @staticmethod
    def _publish_sequence(entries: list[SequenceEntry], destination: str) -> None:
        for entry in entries:
            final_path = pathlib.Path(destination).with_name(pathlib.Path(entry.path).name)
            try:
                content = pathlib.Path(normalize_path_for_platform(pathlib.Path(entry.path))).read_bytes()
            except OSError as exc:
                raise _RenderPublicationError(f"Could not read rendered frame {entry.path}: {exc}") from exc
            # Sequence files have always been raw Nuke output; keep the bytes and the fixed frame names.
            result = GriptapeNodes.handle_request(
                WriteFileRequest(
                    file_path=str(final_path),
                    content=content,
                    skip_metadata_injection=True,
                    coerce_extension_to_match_bytes=False,
                )
            )
            if result.failed():
                raise _RenderPublicationError(f"Could not publish Nuke frame {final_path}: {result.result_details}")

    def _publish_outputs(
        self,
        rendered: dict[str, str],
        declared: dict[str, ManifestOutput],
        sequence_destinations: dict[str, str],
        frame_start: int,
        frame_end: int,
    ) -> set[str]:
        published: dict[str, Any] = {}
        for name, spec in declared.items():
            path = rendered.get(name)
            if path is None or not self._same_output_path(path, spec.path):
                continue
            if spec.type == "Sequence":
                sequence = self._scan_sequence(spec.path, frame_start, frame_end)
                if sequence is None or not all(self._is_nonempty_file(entry.path) for entry in sequence.entries):
                    continue
                destination = sequence_destinations[name]
                self._publish_sequence(sequence.entries, destination)
                output = self._scan_sequence(destination, frame_start, frame_end)
                if output is None:
                    raise _RenderPublicationError(f"Could not scan published Nuke sequence {destination}")
                published[name] = output
            elif self._is_nonempty_file(spec.path):
                try:
                    published[name] = _path_to_artifact(spec.type, spec.path)
                except (FileLoadError, FileWriteError) as exc:
                    raise _RenderPublicationError(f"Could not publish Nuke output {name!r}: {exc}") from exc
        for name, value in published.items():
            self.parameter_output_values[name] = value
        return set(published)

    @staticmethod
    def _forward_runner_logs(result: JobResult) -> None:
        # NOTE(DH): Engine workers can omit the node name, so these logs may be missing from the node's Logs panel.
        # https://github.com/griptape-ai/griptape-nodes-engine/issues/6557
        for line in result.stdout_diagnostics:
            _logger.info("Nuke: %s", line)
        for level, line in result.stderr_diagnostics:
            _logger.log(level, "Nuke (error): %s", line)
        if result.omitted_log_lines:
            _logger.warning("Omitted %d Nuke log lines.", result.omitted_log_lines)

    def _report_render_failure(self, error: Exception) -> None:
        self._set_status_results(was_successful=False, result_details=f"FAILURE: {error}")
        self._handle_failure_exception(error)

    def process(self) -> None:
        self._clear_execution_status()
        resolution = self._resolve_script_path()
        if resolution.path is None:
            raise ValueError(describe_failure(resolution))
        script_path = resolution.path
        sidecar = self._load_annotations(script_path)
        if error := sidecar.error or self._port_mismatch(script_path, sidecar):
            self._report_render_failure(RuntimeError(error))
            return

        empty_sidecar_is_error = _get_config_value("nuke.empty_sidecar_is_error") is not False
        if empty_sidecar_is_error and not sidecar.annotations:
            self._report_render_failure(
                RuntimeError(
                    _NO_ANNOTATIONS_WARNING
                    + " To run the script without inputs or outputs, turn off nuke.empty_sidecar_is_error in Library Settings."
                )
            )
            return

        try:
            target = self._resolve_launch_target()
            launch, env = self._prepare_headless(target, _RUNNER_SCRIPT)
        except (ValueError, OSError, NotImplementedError) as exc:
            self._report_render_failure(exc)
            return

        frame_start = _parse_frame(self.get_parameter_value("frame_start"))
        frame_end = _parse_frame(self.get_parameter_value("frame_end"))

        inputs: dict[str, ManifestInput] = {}
        outputs: dict[str, ManifestOutput] = {}
        input_tmp_paths: list[str] = []
        output_tmp_paths: list[str] = []
        sequence_destinations: dict[str, str] = {}
        sequence_staging_dirs: list[str] = []
        _run_id = uuid.uuid4().hex[:8]

        try:
            for ann in sidecar.annotations:
                if ann.role == "input":
                    raw_input = self.get_parameter_value(ann.gt_name) or ""
                    sequence = _sequence_to_path_and_range(raw_input, ann.gt_name)
                    if sequence is not None:
                        _warn_if_outside_render_range(ann.gt_name, sequence, frame_start, frame_end)
                        inputs[ann.gt_name] = ManifestInput(
                            path=sequence.path, node=ann.node_name, first=sequence.first, last=sequence.last
                        )
                        continue
                    inputs[ann.gt_name] = ManifestInput(
                        path=self._artifact_to_path(
                            raw_input,
                            name=ann.gt_name,
                            _cleanup=input_tmp_paths,
                        ),
                        node=ann.node_name,
                    )
                # ImageSequenceArtifact: backward-compat for sidecars annotated before engine 0.93
                elif ann.gt_type in ("ImageSequenceArtifact", "Sequence"):
                    destination = pathlib.Path(self._resolve_sequence_output_path(ann.gt_name))
                    staging_dir = destination.parent.with_name(f".{destination.parent.name}-{_run_id}")
                    directory = GriptapeNodes.handle_request(
                        MakeDirectoryRequest(path=str(staging_dir), exist_ok=False)
                    )
                    if directory.failed():
                        self._report_render_failure(
                            RuntimeError(f"Could not create Nuke output directory: {directory.result_details}")
                        )
                        return
                    sequence_staging_dirs.append(str(staging_dir))
                    sequence_destinations[ann.gt_name] = destination.as_posix()
                    outputs[ann.gt_name] = ManifestOutput(
                        path=(staging_dir / destination.name).as_posix(), node=ann.node_name, type="Sequence"
                    )
                else:
                    suffix = _TEMP_SUFFIX.get(ann.gt_type or "", ".png")
                    placeholder_dest = ProjectFileDestination.from_situation(
                        f"{self.name}_{_run_id}_{ann.gt_name}{suffix}", "save_temp_file"
                    )
                    # Pre-create the output file so Nuke has a known path to write into.
                    # The runner overwrites this placeholder; after the run _path_to_artifact
                    # reads it and re-saves to save_node_output so downstream nodes get a
                    # persistent URL. The placeholder is cleaned up in the finally block.
                    placeholder_path = self._write_scratch_file(str(placeholder_dest.resolve()), b"")
                    output_tmp_paths.append(placeholder_path)
                    outputs[ann.gt_name] = ManifestOutput(
                        path=placeholder_path,
                        node=ann.node_name,
                        type=ann.gt_type or "ImageArtifact",
                    )

            knob_overrides = self._build_knob_overrides(sidecar.expose_knobs)

            manifest = JobManifest(
                script=script_path,
                inputs=inputs,
                outputs=outputs,
                knob_overrides=knob_overrides,
                frame_range=[frame_start, frame_end],
                empty_sidecar_is_error=empty_sidecar_is_error,
            )
            try:
                result = _start_headless_job(launch, manifest, env=env)
            except NukeLaunchError as exc:
                self._report_render_failure(exc)
                return

            self._forward_runner_logs(result)
            if failure := _headless_failure(
                result,
                "Nuke exited with return code {code}. See Logs for details.",
                _FAILURE_LOG_LINES,
                log_line_length=_FAILURE_LOG_LINE_LENGTH,
            ):
                self._report_render_failure(RuntimeError(failure))
                return

            if not outputs:
                self._set_status_results(was_successful=True, result_details="Script ran. No outputs were rendered.")
                return

            try:
                published = self._publish_outputs(
                    result.outputs, outputs, sequence_destinations, frame_start, frame_end
                )
            except _RenderPublicationError as exc:
                self._report_render_failure(exc)
                return
            missing = outputs.keys() - published
            if len(missing) == len(outputs):
                self._report_render_failure(
                    RuntimeError(f"Nuke produced none of the declared outputs: {', '.join(sorted(missing))}.")
                )
                return

            message = "Render complete."
            if missing:
                message = f"Render complete with missing outputs: {', '.join(sorted(missing))}."
                _logger.warning("%s", message)
            self._set_status_results(was_successful=True, result_details=message)
        finally:
            for p in input_tmp_paths + output_tmp_paths + sequence_staging_dirs:
                cleanup = GriptapeNodes.handle_request(
                    DeleteFileRequest(
                        path=p, workspace_only=False, deletion_behavior=DeletionBehavior.PERMANENTLY_DELETE
                    )
                )
                if cleanup.failed():
                    _logger.warning("Could not delete Nuke scratch file %s: %s", p, cleanup.result_details)
