"""Unit tests for NukeScriptNode — pure logic only, no Nuke process spawned."""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from griptape_nodes.common.sequences.models import MissingItemPolicy, Sequence, SequenceEntry
from griptape_nodes.exe_types.core_types import Parameter, ParameterMessage
from griptape_nodes.files.file import FileLoadError, FileWriteError
from griptape_nodes.retained_mode.events.base_events import ResultPayload
from griptape_nodes.retained_mode.events.config_events import GetConfigValueRequest
from griptape_nodes.retained_mode.events.os_events import (
    DeleteFileRequest,
    DeleteFileResultSuccess,
    DeletionOutcome,
    FileIOFailureReason,
    MakeDirectoryRequest,
    MakeDirectoryResultFailure,
    MakeDirectoryResultSuccess,
    WriteFileRequest,
    WriteFileResultFailure,
    WriteFileResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import GetPathForMacroResultSuccess
from griptape_nodes.retained_mode.events.secrets_events import GetSecretValueRequest, GetSecretValueResultSuccess
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes
from griptape_nodes.traits.options import Options

from execution.installations import NukeInstallation
from execution.provider import JobResult, JobStatus
from nuke_nodes.nuke_script_node import (
    NukeScriptNode,
    SequencePathAndRange,
    _coerce_knob_value,
    _get_config_value,
    _path_to_artifact,
    _sequence_to_path_and_range,
    _warn_if_outside_render_range,
)
from script_parser.annotation import GriptapeAnnotation
from script_parser.sidecar import write_sidecar
from tests.unit.nuke_script_node_fakes import answer_config_requests
from tests.unit.nuke_script_node_fakes import make_nuke_script_node as _make_node

FIXTURES = Path(__file__).parent / "fixtures"
_INSTALLATION_ERROR = "Nuke installation 'Broken Nuke' in nuke.installations: launch_args must be a JSON string"


# ---------------------------------------------------------------------------
# Module-level pure functions
# ---------------------------------------------------------------------------


def _mock_project_file_destination(
    location: str = "http://static/file", resolved_path: str = "/fake/temp/placeholder.png"
) -> MagicMock:
    mock_saved = MagicMock()
    mock_saved.location = location
    mock_dest_instance = MagicMock()
    mock_dest_instance.write_bytes.return_value = mock_saved
    mock_dest_instance.resolve.return_value = resolved_path
    mock_dest_cls = MagicMock()
    mock_dest_cls.from_situation.return_value = mock_dest_instance
    return mock_dest_cls


class TestPathToArtifact:
    def test_video_url_artifact_returns_video_url_artifact(self, tmp_path: Path) -> None:
        video_file = tmp_path / "clip.mp4"
        video_file.write_bytes(b"\x00" * 16)

        mock_dest_cls = _mock_project_file_destination("http://static/clip.mp4")
        mock_file = MagicMock()
        mock_file.read_bytes.return_value = b"\x00" * 16

        with (
            patch("nuke_nodes.nuke_script_node.File", return_value=mock_file),
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
        ):
            result = _path_to_artifact("VideoUrlArtifact", str(video_file))

        from griptape.artifacts import VideoUrlArtifact

        assert isinstance(result, VideoUrlArtifact)
        assert result.value == "http://static/clip.mp4"

    def test_image_artifact_unchanged(self, tmp_path: Path) -> None:
        img_file = tmp_path / "out.png"
        img_file.write_bytes(b"\x89PNG")

        mock_dest_cls = _mock_project_file_destination("http://static/out.png")
        mock_file = MagicMock()
        mock_file.read_bytes.return_value = b"\x89PNG"

        with (
            patch("nuke_nodes.nuke_script_node.File", return_value=mock_file),
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
        ):
            result = _path_to_artifact("ImageArtifact", str(img_file))

        from griptape.artifacts import ImageUrlArtifact

        assert isinstance(result, ImageUrlArtifact)

    def test_three_d_artifact_glb_path_produces_artifact(self, tmp_path: Path) -> None:
        glb_file = tmp_path / "model.glb"
        glb_file.write_bytes(b"glTF")

        mock_dest_cls = _mock_project_file_destination("http://static/model.glb")
        mock_file = MagicMock()
        mock_file.read_bytes.return_value = b"glTF"

        with (
            patch("nuke_nodes.nuke_script_node.File", return_value=mock_file),
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
        ):
            result = _path_to_artifact("ThreeDUrlArtifact", str(glb_file))

        assert result is not None

    def test_three_d_artifact_gltf_path_produces_artifact(self, tmp_path: Path) -> None:
        gltf_file = tmp_path / "model.gltf"
        gltf_file.write_bytes(b"{}")

        mock_dest_cls = _mock_project_file_destination("http://static/model.gltf")
        mock_file = MagicMock()
        mock_file.read_bytes.return_value = b"{}"

        with (
            patch("nuke_nodes.nuke_script_node.File", return_value=mock_file),
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
        ):
            result = _path_to_artifact("GLTFUrlArtifact", str(gltf_file))

        assert result is not None

    def test_three_d_artifact_non_glb_raises_value_error(self, tmp_path: Path) -> None:
        obj_file = tmp_path / "model.obj"
        obj_file.write_bytes(b"v 0 0 0")

        with pytest.raises(ValueError, match=r"\.obj"):
            _path_to_artifact("ThreeDUrlArtifact", str(obj_file))


def _mock_artifact_to_path_dest(resolved_path: str = "/fake/temp/input.mp4") -> MagicMock:
    dest = MagicMock()
    dest.resolve.return_value = resolved_path
    mock_cls = MagicMock()
    mock_cls.from_situation.return_value = dest
    return mock_cls


class TestArtifactToPath:
    def test_video_url_artifact_http_downloads_to_project_temp(self) -> None:
        node = _make_node()

        try:
            from griptape.artifacts import VideoUrlArtifact

            artifact = VideoUrlArtifact(value="http://example.com/clip.mp4")
        except ImportError:
            pytest.skip("griptape not installed")

        fake_response = MagicMock()
        fake_response.__enter__ = MagicMock(return_value=fake_response)
        fake_response.__exit__ = MagicMock(return_value=False)
        fake_response.read.return_value = b"\x00" * 8

        mock_dest_cls = _mock_artifact_to_path_dest("/fake/temp/input_resolve.mp4")
        canonical_path = "/fake/temp/input_canonical.mp4"

        with (
            patch("nuke_nodes.nuke_script_node.urllib.request.urlopen", return_value=fake_response) as mock_open,
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as mock_gtn,
        ):
            write_result = MagicMock(spec=WriteFileResultSuccess)
            write_result.final_file_path = canonical_path
            mock_gtn.handle_request.return_value = write_result
            result = node._artifact_to_path(artifact, name="my_input")

        mock_open.assert_called_once()
        assert result == canonical_path
        call_args = mock_dest_cls.from_situation.call_args
        filename, situation = call_args[0]
        assert situation == "save_temp_file"
        assert "NukeScriptNode1" in filename
        assert "my_input" in filename
        assert filename.endswith(".mp4")

    def test_video_url_artifact_http_appends_to_cleanup_list(self) -> None:
        node = _make_node()

        try:
            from griptape.artifacts import VideoUrlArtifact

            artifact = VideoUrlArtifact(value="http://example.com/clip.mp4")
        except ImportError:
            pytest.skip("griptape not installed")

        fake_response = MagicMock()
        fake_response.__enter__ = MagicMock(return_value=fake_response)
        fake_response.__exit__ = MagicMock(return_value=False)
        fake_response.read.return_value = b"\x00" * 8

        cleanup: list[str] = []
        mock_dest_cls = _mock_artifact_to_path_dest("/fake/temp/input_resolve.mp4")
        canonical_path = "/fake/temp/input_canonical.mp4"

        with (
            patch("nuke_nodes.nuke_script_node.urllib.request.urlopen", return_value=fake_response),
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as mock_gtn,
        ):
            write_result = MagicMock(spec=WriteFileResultSuccess)
            write_result.final_file_path = canonical_path
            mock_gtn.handle_request.return_value = write_result
            node._artifact_to_path(artifact, name="my_input", _cleanup=cleanup)

        assert cleanup == [canonical_path]

    def test_bytes_artifact_writes_to_project_temp_file(self) -> None:
        node = _make_node()

        class FakeArtifact:
            value = b"\x89PNG\x00"

        mock_dest_cls = _mock_artifact_to_path_dest("/fake/temp/input_resolve.png")
        canonical_path = "/fake/temp/input_canonical.png"
        cleanup: list[str] = []

        with (
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as mock_gtn,
        ):
            write_result = MagicMock(spec=WriteFileResultSuccess)
            write_result.final_file_path = canonical_path
            mock_gtn.handle_request.return_value = write_result
            result = node._artifact_to_path(FakeArtifact(), name="img_in", _cleanup=cleanup)

        assert result == canonical_path
        call_args = mock_dest_cls.from_situation.call_args
        filename, situation = call_args[0]
        assert situation == "save_temp_file"
        assert "NukeScriptNode1" in filename
        assert "img_in" in filename
        assert filename.endswith(".png")
        assert cleanup == [canonical_path]

    def test_bytes_artifact_raises_on_write_failure(self) -> None:
        node = _make_node()

        class FakeArtifact:
            value = b"\x89PNG\x00"

        mock_dest_cls = _mock_artifact_to_path_dest("/fake/temp/input.png")
        mock_failure = MagicMock(spec=WriteFileResultFailure)

        with (
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as mock_gtn,
        ):
            mock_gtn.handle_request.return_value = mock_failure
            with pytest.raises(RuntimeError, match="scratch file"):
                node._artifact_to_path(FakeArtifact(), name="img_in")

    def test_video_url_artifact_local_path_returned_unchanged(self) -> None:
        node = _make_node()

        try:
            from griptape.artifacts import VideoUrlArtifact

            artifact = VideoUrlArtifact(value="/local/clip.mp4")
        except ImportError:
            pytest.skip("griptape not installed")

        result = node._artifact_to_path(artifact)
        assert result == "/local/clip.mp4"

    def test_sequence_constructs_hash_pattern_path(self) -> None:
        try:
            from griptape_nodes.common.sequences import MissingItemPolicy  # type: ignore  # noqa: PLC0415, I001
            from griptape_nodes.common.sequences import Sequence as GtSequence  # type: ignore  # noqa: PLC0415, I001
        except ImportError:
            pytest.skip("griptape_nodes.common.sequences not available in this engine version")

        seq = GtSequence(
            entries=[],
            first=1001,
            last=1002,
            discovered_first=1001,
            discovered_last=1002,
            padding=4,
            pattern="frame_####.png",
            directory="/out/frames",
            policy=MissingItemPolicy.SPLIT,
            present_numbers={1001, 1002},
        )
        node = _make_node()
        result = node._artifact_to_path(seq)
        assert result == "/out/frames/frame_####.png"


class TestWarnIfOutsideRenderRange:
    @pytest.mark.parametrize(
        ("first", "last", "expected"),
        [
            (10, 20, False),
            (1, 15, False),
            (15, 30, False),
            (5, 10, False),
            (20, 25, False),
            (1, 9, True),
            (21, 30, True),
        ],
    )
    def test_warns_only_when_no_frame_overlaps_the_render(
        self, caplog: pytest.LogCaptureFixture, first: int, last: int, expected: bool
    ) -> None:
        """Render range is 10-20; a sequence warns only when it shares no frame with it."""
        with caplog.at_level(logging.WARNING):
            _warn_if_outside_render_range("plate", SequencePathAndRange("/x.####.png", first, last), 10, 20)
        assert bool(caplog.records) is expected

    def test_the_warning_names_the_parameter_and_both_ranges(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            _warn_if_outside_render_range("plate", SequencePathAndRange("/x.####.png", 1, 5), 10, 20)
        assert "'plate'" in caplog.text
        assert "1-5" in caplog.text
        assert "10-20" in caplog.text


def _make_sequence(
    pattern: str, padding: int, first: int = 1001, last: int = 1002, directory: str = "/out/frames"
) -> Sequence:
    return Sequence(
        entries=[],
        first=first,
        last=last,
        discovered_first=first,
        discovered_last=last,
        padding=padding,
        pattern=pattern,
        directory=directory,
        policy=MissingItemPolicy.SPLIT,
        present_numbers=set(range(first, last + 1)),
    )


class TestSequenceToPathAndRange:
    def test_returns_path_with_first_and_last(self) -> None:
        result = _sequence_to_path_and_range(_make_sequence("frame_####.png", 4, first=1001, last=1048))
        assert result == SequencePathAndRange("/out/frames/frame_####.png", 1001, 1048)

    def test_printf_token_is_rewritten_to_hashes(self) -> None:
        """Nuke reads `#` and `%0Nd`; the engine's scanner also emits `@` and `$F`."""
        result = _sequence_to_path_and_range(_make_sequence("frame_%04d.png", 4))
        assert result is not None
        assert result.path == "/out/frames/frame_####.png"

    def test_at_token_is_rewritten_to_hashes(self) -> None:
        result = _sequence_to_path_and_range(_make_sequence("frame_@@@@.png", 4))
        assert result is not None
        assert result.path == "/out/frames/frame_####.png"

    def test_backslashes_normalised_to_forward_slashes(self) -> None:
        result = _sequence_to_path_and_range(_make_sequence("frame_####.png", 4, directory="C:\\shows\\bg"))
        assert result is not None
        assert result.path == "C:/shows/bg/frame_####.png"

    def test_returns_none_for_non_sequence(self) -> None:
        assert _sequence_to_path_and_range("/tmp/plate.png") is None
        assert _sequence_to_path_and_range(None) is None

    def test_macro_directory_is_resolved_to_an_absolute_path(self) -> None:
        """ScanSequencesRequest preserves macros, so Sequence.directory can be {inputs}/x."""
        result = MagicMock(spec=GetPathForMacroResultSuccess)
        result.absolute_path = "/workspace/inputs/probe"
        with patch.object(GriptapeNodes, "handle_request", return_value=result):
            resolved = _sequence_to_path_and_range(_make_sequence("frame_####.png", 4, directory="{inputs}/probe"))
        assert resolved is not None
        assert resolved.path == "/workspace/inputs/probe/frame_####.png"

    def test_plain_directory_never_reaches_the_engine(self) -> None:
        with patch.object(GriptapeNodes, "handle_request") as handle:
            result = _sequence_to_path_and_range(_make_sequence("frame_####.png", 4))
        handle.assert_not_called()
        assert result is not None
        assert result.path == "/out/frames/frame_####.png"

    def test_empty_scan_is_rejected_rather_than_becoming_a_root_path(self) -> None:
        """ScanSequence synthesises first=0/last=-1/pattern="" when nothing matched."""
        empty = _make_sequence("", 0, first=0, last=-1, directory="")
        with pytest.raises(ValueError, match="no frames"):
            _sequence_to_path_and_range(empty, "plate")

    def test_rejection_names_the_parameter(self) -> None:
        empty = _make_sequence("", 0, first=0, last=-1, directory="")
        with pytest.raises(ValueError, match="'plate'"):
            _sequence_to_path_and_range(empty, "plate")


class TestCoerceKnobValue:
    def test_integer_string(self) -> None:
        assert _coerce_knob_value("42") == 42
        assert isinstance(_coerce_knob_value("42"), int)

    def test_float_string(self) -> None:
        assert _coerce_knob_value("3.14") == pytest.approx(3.14)
        assert isinstance(_coerce_knob_value("3.14"), float)

    def test_plain_string(self) -> None:
        assert _coerce_knob_value("hello") == "hello"
        assert isinstance(_coerce_knob_value("hello"), str)

    def test_negative_int(self) -> None:
        assert _coerce_knob_value("-5") == -5

    def test_scientific_notation(self) -> None:
        result = _coerce_knob_value("1e3")
        assert result == pytest.approx(1000.0)


# ---------------------------------------------------------------------------
# NukeScriptNode class — tested via a lightweight mock of the framework base
# ---------------------------------------------------------------------------


class TestRefreshDynamicPorts:
    def test_clears_old_ports_on_missing_file(self, tmp_path: Path) -> None:
        node = _make_node()
        node._dynamic_param_names = ["old_param"]
        node._refresh_dynamic_ports(str(tmp_path / "nonexistent.nk"))
        node.remove_parameter_element_by_name.assert_called_once_with("old_param")
        assert node._dynamic_param_names == []

    def test_reads_sidecar_and_adds_ports(self, tmp_path: Path) -> None:
        # Use the real annotated fixture
        nk_fixture = FIXTURES / "constant_write.nk"
        if not nk_fixture.exists():
            pytest.skip("constant_write.nk fixture not present")

        node = _make_node()
        node._refresh_dynamic_ports(str(nk_fixture))

        # At least one parameter added for each annotation
        assert node.add_parameter.called

    def test_no_ports_added_for_unannotated_script(self, tmp_path: Path) -> None:
        nk_fixture = FIXTURES / "no_annotations.nk"
        if not nk_fixture.exists():
            pytest.skip("no_annotations.nk fixture not present")

        node = _make_node()
        node._refresh_dynamic_ports(str(nk_fixture))
        # No dynamic ports should be registered
        assert node._dynamic_param_names == []

    def test_image_sequence_output_port_is_sequence_type(self, tmp_path: Path) -> None:
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "seq.nk"
        nk_file.write_text("")
        (tmp_path / "seq.gt.json").write_text("{}")
        ann = GriptapeAnnotation(node_name="Write1", role="output", gt_name="frames", gt_type="Sequence")

        node = _make_node()
        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), [ann])
        node._refresh_dynamic_ports(str(nk_file))

        created = {c.args[0].name: c.args[0] for c in node.add_parameter.call_args_list}
        assert "frames" in created
        assert created["frames"].type == "Sequence"
        assert created["frames"].output_type == "Sequence"

    def test_image_sequence_artifact_backward_compat_port_is_sequence_type(self, tmp_path: Path) -> None:
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "compat.nk"
        nk_file.write_text("")
        (tmp_path / "compat.gt.json").write_text("{}")
        ann = GriptapeAnnotation(node_name="Write1", role="output", gt_name="frames", gt_type="ImageSequenceArtifact")

        node = _make_node()
        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), [ann])
        node._refresh_dynamic_ports(str(nk_file))

        created = {c.args[0].name: c.args[0] for c in node.add_parameter.call_args_list}
        assert "frames" in created
        assert created["frames"].type == "Sequence"
        assert created["frames"].output_type == "Sequence"

    def test_input_port_includes_sequence_in_input_types(self, tmp_path: Path) -> None:
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "seq_in.nk"
        nk_file.write_text("")
        (tmp_path / "seq_in.gt.json").write_text("{}")
        ann = GriptapeAnnotation(node_name="Read1", role="input", gt_name="src", gt_type="ImageArtifact")

        node = _make_node()
        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), [ann])
        node._refresh_dynamic_ports(str(nk_file))

        created = {c.args[0].name: c.args[0] for c in node.add_parameter.call_args_list}
        assert "src" in created
        assert "Sequence" in created["src"].input_types


@pytest.fixture
def script_copy(tmp_path: Path) -> Path:
    script = tmp_path / "comp.nk"
    shutil.copyfile(FIXTURES / "constant_write.nk", script)
    return script


class TestSidecarWarnings:
    @pytest.mark.parametrize("invalid_sidecar", ["invalid-json", "invalid-annotations", "port-name-collision"])
    def test_invalid_sidecar_keeps_existing_ports(self, script_copy: Path, invalid_sidecar: str) -> None:
        sidecar = script_copy.with_suffix(".gt.json")
        shutil.copyfile(FIXTURES / "constant_write.gt.json", sidecar)
        node = _make_node()
        node._refresh_dynamic_ports(str(script_copy))
        node.remove_parameter_element_by_name.reset_mock()
        if invalid_sidecar == "invalid-json":
            sidecar.write_text("{", encoding="utf-8")
        else:
            contents = json.loads(sidecar.read_text(encoding="utf-8"))
            if invalid_sidecar == "invalid-annotations":
                contents["annotations"][0]["gt_name"] = []
            else:
                contents["annotations"][0]["gt_name"] = "Bg_color"
            sidecar.write_text(json.dumps(contents), encoding="utf-8")

        node._refresh_dynamic_ports(str(script_copy))

        node.remove_parameter_element_by_name.assert_not_called()
        assert "constantoutput" in node._dynamic_param_names
        assert "Open in Nuke" in node._annotation_warning.value

    def test_refresh_uses_annotations_and_fallback_types_when_the_knob_cache_is_malformed(
        self, script_copy: Path
    ) -> None:
        sidecar = script_copy.with_suffix(".gt.json")
        contents = json.loads((FIXTURES / "constant_write.gt.json").read_text(encoding="utf-8"))
        contents["knob_schema"]["nodes"] = []
        contents["annotations"][1]["gt_expose"].append({"knob": "Bg.xpos", "type": "Int_Knob"})
        sidecar.write_text(json.dumps(contents), encoding="utf-8")
        node = _make_node()

        error = node._refresh_dynamic_ports(str(script_copy))

        assert error is None
        assert {param.name: param.type for param in node.parameters} == {
            "constantoutput": "ImageArtifact",
            "Bg_color": "str",
            "Bg_xpos": "int",
        }
        assert node._annotation_warning.hide

    def test_rejects_whitespace_in_exposed_control_names_before_rebuilding_ports(self, script_copy: Path) -> None:
        sidecar = script_copy.with_suffix(".gt.json")
        shutil.copyfile(FIXTURES / "constant_write.gt.json", sidecar)
        node = _make_node()
        node._refresh_dynamic_ports(str(script_copy))
        node.remove_parameter_element_by_name.reset_mock()
        contents = json.loads(sidecar.read_text(encoding="utf-8"))
        contents["annotations"][1]["gt_expose"][0]["knob"] = "Bg.bad color"
        sidecar.write_text(json.dumps(contents), encoding="utf-8")

        error = node._refresh_dynamic_ports(str(script_copy))

        assert error is not None and "Bg_bad color" in error
        node.remove_parameter_element_by_name.assert_not_called()

    @pytest.mark.parametrize("sidecar_state", ["missing", "empty", "knob-only"])
    def test_warns_when_no_inputs_or_outputs_are_annotated(self, script_copy: Path, sidecar_state: str) -> None:
        from script_parser.annotation import ExposedKnob

        if sidecar_state != "missing":
            knobs = [ExposedKnob("Bg", "Bg.color", "Bg", "color", "Bg_color")] if sidecar_state == "knob-only" else []
            write_sidecar(str(script_copy.with_suffix(".gt.json")), str(script_copy), [], knobs)
        node = _make_node()

        node._refresh_dynamic_ports(str(script_copy))

        assert "This node has no inputs or outputs." in node._annotation_warning.value
        assert not node._annotation_warning.hide

    def test_warns_for_unreadable_sidecar(self, script_copy: Path) -> None:
        script_copy.with_suffix(".gt.json").mkdir()
        node = _make_node()

        node._refresh_dynamic_ports(str(script_copy))

        assert "Could not read" in node._annotation_warning.value
        assert not node._annotation_warning.hide

    def test_warns_after_script_changes_and_clears_when_sidecar_is_repaired(self, script_copy: Path) -> None:
        from script_parser.annotation import GriptapeAnnotation

        sidecar = script_copy.with_suffix(".gt.json")
        output = GriptapeAnnotation("ConstantOutput", "output", "result", "ImageArtifact")
        write_sidecar(str(sidecar), str(script_copy), [output])
        node = _make_node()
        node.get_parameter_value.side_effect = {"script_path": str(script_copy)}.get
        node._refresh_dynamic_ports(str(script_copy))
        shutil.copyfile(FIXTURES / "no_annotations.nk", script_copy)
        node.remove_parameter_element_by_name.reset_mock()

        state = node._load_annotations(str(script_copy))

        assert state.annotations == [output]
        assert "changed since it was annotated" in node._annotation_warning.value
        assert not node._annotation_warning.hide
        node.remove_parameter_element_by_name.assert_not_called()

        write_sidecar(str(sidecar), str(script_copy), [output])
        node._refresh_dynamic_ports(str(script_copy))
        assert node._annotation_warning.hide


class TestInitMetadataGroupPreCreation:
    def test_pre_creates_groups_from_metadata(self) -> None:
        metadata: dict = {"_nuke_dynamic_groups": ["Outputs", "GradeRed"]}

        node = NukeScriptNode.__new__(NukeScriptNode)
        node.remove_node_element = MagicMock()
        node._create_status_parameters = MagicMock()

        # Track interleaved call order across add_parameter and add_node_element.
        call_sequence: list[tuple[str, Any]] = []
        node.add_parameter = MagicMock(side_effect=lambda p: call_sequence.append(("param", p)))
        node.add_node_element = MagicMock(side_effect=lambda g: call_sequence.append(("group", g)))

        # super().__init__() is called bound, so side_effect receives (name, meta) — no self.
        # Use a closure to set metadata on the pre-created node instance.
        def fake_super_init(name: str, meta: dict | None = None) -> None:
            node.metadata = meta or {}

        with (
            patch("nuke_nodes.nuke_script_node.SuccessFailureNode.__init__", side_effect=fake_super_init),
            patch("nuke_nodes.nuke_script_node.GriptapeNodes"),
            patch("nuke_nodes.nuke_script_node.merged_installations", return_value=[]),
        ):
            node.__init__("TestNode", metadata)

        assert "Outputs" in node._dynamic_group_names
        assert "GradeRed" in node._dynamic_group_names

        # Dynamic groups must appear AFTER all static add_parameter calls in the
        # interleaved call sequence so the node UI shows static params first.
        last_static_param_pos = max(i for i, (kind, _) in enumerate(call_sequence) if kind == "param")
        first_dynamic_group_pos = min(
            i
            for i, (kind, obj) in enumerate(call_sequence)
            if kind == "group" and hasattr(obj, "name") and obj.name in {"Outputs", "GradeRed"}
        )
        assert last_static_param_pos < first_dynamic_group_pos, (
            "dynamic groups were added before static params — ordering is wrong"
        )


class TestRefreshDynamicPortsMetadata:
    def test_persists_group_names_to_metadata(self, tmp_path: Path) -> None:
        node = _make_node()
        node.metadata = {}
        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")
        node._refresh_dynamic_ports(str(nk_file))
        assert "_nuke_dynamic_groups" in node.metadata
        assert isinstance(node.metadata["_nuke_dynamic_groups"], list)

    def test_float_exposed_knob_gets_slider_trait(self, tmp_path: Path) -> None:
        from griptape_nodes.traits.slider import Slider

        from script_parser.annotation import ExposedKnob

        nk_file = tmp_path / "grade.nk"
        nk_file.write_text("")

        ek = ExposedKnob(
            source_node="Grade1",
            knob_ref="Grade1.multiply",
            target_node="Grade1",
            target_knob="multiply",
            param_name="Grade1_multiply",
            knob_type="AColor_Knob",
        )

        node = _make_node()
        node.metadata = {}

        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), [], [ek])
        node._refresh_dynamic_ports(str(nk_file))

        # Capture the Parameter passed to add_parameter for Grade1_multiply
        created_params = {call.args[0].name: call.args[0] for call in node.add_parameter.call_args_list}
        assert "Grade1_multiply" in created_params
        param = created_params["Grade1_multiply"]
        from griptape_nodes.exe_types.core_types import Trait

        traits = param.find_elements_by_type(Trait)
        assert any(isinstance(t, Slider) for t in traits), "float param should have Slider trait"


def test_refresh_ui_rediscovers_installations_and_keeps_the_selection(tmp_path: Path) -> None:
    configured = NukeInstallation("Studio", str(tmp_path / "studio.exe"))
    discovered = NukeInstallation("New Nuke", str(tmp_path / "new.exe"))
    node = _make_node()
    options = Options(choices=[configured.display_name])
    parameter = Parameter(name="nuke_installation")
    parameter.add_trait(options)
    node.get_parameter_by_name = MagicMock(return_value=parameter)
    node.get_parameter_value.side_effect = {"nuke_installation": configured.display_name}.get
    node.set_parameter_value = MagicMock()
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[discovered]) as discover,
    ):
        engine.handle_request.side_effect = answer_config_requests({"nuke.installations": [configured.to_dict()]})

        result = node._on_refresh_ui(MagicMock(), MagicMock())

    assert result.success
    assert options.choices == [configured.display_name, discovered.display_name]
    discover.assert_called_once_with()
    node.set_parameter_value.assert_not_called()


def test_node_creation_explains_invalid_installation_settings() -> None:
    node = NukeScriptNode.__new__(NukeScriptNode)
    node.metadata = {}
    node.add_node_element = MagicMock()
    node.add_parameter = MagicMock()
    node._create_status_parameters = MagicMock()
    config = {"nuke.installations": {"Broken Nuke": {"launch_args": ["nuke-16"]}}}

    with (
        patch("nuke_nodes.nuke_script_node.SuccessFailureNode.__init__"),
        patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests(config)),
    ):
        node.__init__("Nuke Script")

    elements = [call.args[0] for call in node.add_node_element.call_args_list]
    message = next(element for element in elements if element.name == "installation_config_error")
    assert isinstance(message, ParameterMessage)
    assert not message.hide
    assert _INSTALLATION_ERROR in message.value
    assert node._annotation_warning.hide


def test_refresh_ui_keeps_the_selection_until_installation_config_is_fixed(tmp_path: Path) -> None:
    # Given a previously valid selection and an unrelated installation with an invalid field.
    studio = NukeInstallation("Studio Nuke", str(tmp_path / "studio.exe"))
    node = _make_node()
    options = Options(choices=[studio.display_name])
    parameter = Parameter(name="nuke_installation")
    parameter.add_trait(options)
    node.get_parameter_by_name = MagicMock(return_value=parameter)
    node.get_parameter_value.side_effect = {"nuke_installation": studio.display_name}.get
    node.set_parameter_value = MagicMock()
    config = {"nuke.installations": [studio.to_dict(), {"display_name": "Broken Nuke", "launch_args": 0}]}

    with (
        patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests(config)),
        patch("execution.installations.auto_discover_installations", return_value=[]) as discover,
    ):
        # When Refresh UI reads the bad configuration, then the choices are left alone.
        failed = node._on_refresh_ui(MagicMock(), MagicMock())
        assert not failed.success
        assert not failed.altered_workflow_state
        assert _INSTALLATION_ERROR in failed.details
        assert node._installation_config_error.value == failed.details
        assert not node._installation_config_error.hide
        assert options.choices == [studio.display_name]
        discover.assert_not_called()

        # When the bad entry is fixed, then Refresh UI clears the message and updates the choices.
        config["nuke.installations"][1]["launch_args"] = "nuke-16"
        refreshed = node._on_refresh_ui(MagicMock(), MagicMock())

    assert refreshed.success
    assert node._installation_config_error.hide
    assert node._installation_config_error.value == ""
    assert options.choices == [studio.display_name, "Broken Nuke"]
    node.set_parameter_value.assert_not_called()


class TestAfterValueSet:
    def test_always_calls_refresh_on_script_path(self) -> None:
        node = _make_node()
        node._refresh_dynamic_ports = MagicMock()
        mock_param = MagicMock()
        mock_param.name = "script_path"
        node.after_value_set(mock_param, "/some/script.nk")
        node._refresh_dynamic_ports.assert_called_once_with("/some/script.nk")

    def test_does_not_call_refresh_for_other_params(self) -> None:
        node = _make_node()
        node._refresh_dynamic_ports = MagicMock()
        mock_param = MagicMock()
        mock_param.name = "frame_start"
        node.after_value_set(mock_param, 1001)
        node._refresh_dynamic_ports.assert_not_called()


class TestSettingsReads:
    def test_settings_are_read_with_requests_not_config_manager(self) -> None:
        """A worker refuses ConfigManager while a node runs, so settings must come through a request."""
        node = _make_node()
        settings = {"nuke.executable": "/opt/nuke/Nuke16", "nuke.env": {"OCIO": "/cfg.ocio"}}
        with (
            patch.object(GriptapeNodes, "ConfigManager", side_effect=AssertionError("ConfigManager used")),
            patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests(settings)),
        ):
            target = node._resolve_launch_target()
            env = node._build_env(None)

        assert target.executable_path == "/opt/nuke/Nuke16"
        assert env["OCIO"] == "/cfg.ocio"

    def test_unset_setting_reads_as_none(self) -> None:
        with patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests({})):
            value = _get_config_value("nuke.nuke_path")

        assert value is None


def _deleted_file(request: DeleteFileRequest) -> DeleteFileResultSuccess:
    assert request.path is not None
    return DeleteFileResultSuccess(
        result_details="deleted",
        deleted_path=request.path,
        was_directory=False,
        deleted_paths=[request.path],
        outcome=DeletionOutcome.PERMANENTLY_DELETED,
    )


@pytest.fixture
def render_node(script_copy: Path, nuke_executable: Path) -> Any:
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script_copy),
        "nuke_executable": str(nuke_executable),
    }.get
    node._write_scratch_file = MagicMock(return_value="/fake/scratch.png")
    return node


class TestRenderOutcomes:
    def test_opt_out_allows_an_empty_sidecar(self, render_node: Any) -> None:
        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
        ):
            engine.handle_request.side_effect = answer_config_requests(
                {"nuke.empty_sidecar_is_error": False, "nuke.env": {"OCIO": "/config.ocio"}}
            )
            provider.return_value.result.return_value = JobResult("handle", JobStatus.SUCCEEDED, 0)
            render_node.process()

        manifest = provider.return_value.submit.call_args.args[0]
        assert not manifest.empty_sidecar_is_error
        assert provider.call_args.kwargs["env"]["OCIO"] == "/config.ocio"
        render_node._set_status_results.assert_called_once_with(
            was_successful=True, result_details="Script ran. No outputs were rendered."
        )
        assert not render_node._annotation_warning.hide

    def test_input_only_script_can_run_with_strict_policy(self, render_node: Any, script_copy: Path) -> None:
        write_sidecar(
            str(script_copy.with_suffix(".gt.json")),
            str(script_copy),
            [GriptapeAnnotation("Read1", "input", "plate", "ImageArtifact")],
        )
        render_node._refresh_dynamic_ports(str(script_copy))
        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
        ):
            engine.handle_request.side_effect = answer_config_requests({"nuke.empty_sidecar_is_error": True})
            provider.return_value.result.return_value = JobResult("handle", JobStatus.SUCCEEDED, 0)
            render_node.process()

        manifest = provider.return_value.submit.call_args.args[0]
        assert manifest.empty_sidecar_is_error
        assert set(manifest.inputs) == {"plate"}
        render_node._set_status_results.assert_called_once_with(
            was_successful=True, result_details="Script ran. No outputs were rendered."
        )

    def test_empty_sidecar_is_rejected_before_launch(self, render_node: Any) -> None:
        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes"),
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
        ):
            render_node.process()

        provider.assert_not_called()
        status = render_node._set_status_results.call_args.kwargs
        assert not status["was_successful"]
        assert "Open in Nuke" in status["result_details"]
        assert "nuke.empty_sidecar_is_error" in status["result_details"]
        render_node._handle_failure_exception.assert_called_once()

    @pytest.mark.parametrize(
        "contents",
        [
            "{",
            "[]",
            '{"annotations": [{"gt_role": "output"}]}',
            '{"annotations": [{"gt_role": "output", "node": "Write1", "gt_name": "beauty", "gt_type": []}]}',
        ],
    )
    def test_malformed_sidecar_fails_with_an_actionable_error(
        self, render_node: Any, script_copy: Path, contents: str
    ) -> None:
        script_copy.with_suffix(".gt.json").write_text(contents, encoding="utf-8")

        with patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider:
            render_node.process()

        provider.assert_not_called()
        result = render_node._set_status_results.call_args.kwargs
        assert result["was_successful"] is False
        assert "comp.gt.json" in result["result_details"]
        assert "Open in Nuke" in result["result_details"]

    def test_open_in_nuke_still_launches_with_a_malformed_sidecar(self, render_node: Any, script_copy: Path) -> None:
        script_copy.with_suffix(".gt.json").write_text("{", encoding="utf-8")

        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
            patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=script_copy.parent),
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider.version_output", return_value="Nuke 16.0v4\n"),
            patch("execution.direct.subprocess.Popen") as launch,
        ):
            engine.handle_request.side_effect = answer_config_requests({})
            result = render_node._open_in_nuke(MagicMock(), MagicMock())

        assert result.success
        launch.assert_called_once()
        assert "Could not read" in render_node._annotation_warning.value

    @pytest.mark.parametrize("partial", [False, True])
    def test_reports_missing_declared_outputs(self, render_node: Any, script_copy: Path, partial: bool) -> None:
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        annotations = [
            GriptapeAnnotation("ConstantOutput", "output", name, "ImageArtifact") for name in ("beauty", "mask")
        ]
        write_sidecar(str(script_copy.with_suffix(".gt.json")), str(script_copy), annotations)
        render_node._refresh_dynamic_ports(str(script_copy))
        beauty = script_copy.parent / "beauty.png"
        mask = script_copy.parent / "mask.png"
        beauty.write_bytes(b"rendered" if partial else b"")
        mask.write_bytes(b"")
        unexpected = script_copy.parent / "redirected.png"
        unexpected.write_bytes(b"rendered to an unassigned path")
        render_node._write_scratch_file.side_effect = [beauty.as_posix(), mask.as_posix()]
        returned = {"beauty": beauty.as_posix(), "mask": unexpected.as_posix()}
        answer_config = answer_config_requests({})

        def handle_request(request: object) -> object:
            if isinstance(request, DeleteFileRequest):
                return _deleted_file(request)
            return answer_config(request)

        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination"),
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
            patch("nuke_nodes.nuke_script_node._path_to_artifact", return_value="published") as publish,
        ):
            engine.handle_request.side_effect = handle_request
            provider.return_value.result.return_value = JobResult("handle", JobStatus.SUCCEEDED, 0, outputs=returned)
            render_node.process()

        result = render_node._set_status_results.call_args.kwargs
        assert result["was_successful"] is partial
        assert "mask" in result["result_details"]
        if partial:
            publish.assert_called_once_with("ImageArtifact", beauty.as_posix())
        else:
            publish.assert_not_called()
            render_node._handle_failure_exception.assert_called_once()

    @pytest.mark.parametrize(
        ("error", "reason", "detail"),
        [
            pytest.param(FileLoadError, FileIOFailureReason.PERMISSION_DENIED, "read denied", id="read"),
            pytest.param(FileWriteError, FileIOFailureReason.DISK_FULL, "disk full", id="write"),
        ],
    )
    def test_single_file_publication_error_updates_status_and_routes_to_failed(
        self,
        render_node: Any,
        script_copy: Path,
        error: type[FileLoadError] | type[FileWriteError],
        reason: FileIOFailureReason,
        detail: str,
    ) -> None:
        # Given Nuke rendered a file and the artist connected Failed.
        write_sidecar(
            str(script_copy.with_suffix(".gt.json")),
            str(script_copy),
            [GriptapeAnnotation("Write1", "output", "beauty", "ImageArtifact")],
        )
        render_node._refresh_dynamic_ports(str(script_copy))
        rendered = script_copy.with_name("beauty.png")
        rendered.write_bytes(b"rendered")
        render_node._write_scratch_file.return_value = rendered.as_posix()
        render_node._handle_failure_exception = type(render_node)._handle_failure_exception.__get__(render_node)
        render_node.failure_output = MagicMock()
        render_node._has_outgoing_connections = MagicMock(return_value=True)
        answer_config = answer_config_requests({})

        def handle_request(request: object) -> object:
            if isinstance(request, DeleteFileRequest):
                rendered.unlink()
                return _deleted_file(request)
            return answer_config(request)

        # When Griptape cannot publish the rendered file.
        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination"),
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
            patch("nuke_nodes.nuke_script_node._path_to_artifact", side_effect=error(reason, detail)),
        ):
            engine.handle_request.side_effect = handle_request
            provider.return_value.result.return_value = JobResult(
                "handle", JobStatus.SUCCEEDED, 0, outputs={"beauty": rendered.as_posix()}
            )
            render_node.process()

        # Then Status reports the cause and the existing Failed path handles it.
        render_node._set_status_results.assert_called_once_with(
            was_successful=False, result_details=f"FAILURE: Could not publish Nuke output 'beauty': {detail}"
        )
        render_node._has_outgoing_connections.assert_called_once_with(render_node.failure_output)
        render_node.parameter_output_values.__setitem__.assert_not_called()
        assert not rendered.exists()

    @pytest.mark.parametrize("scenario", ["incomplete", "nuke-failed", "complete", "publication-failed"])
    def test_sequence_publication_uses_current_run_and_preserves_other_frames(
        self, render_node: Any, script_copy: Path, nuke_executable: Path, scenario: str
    ) -> None:
        from griptape_nodes.retained_mode.events.os_events import ScanSequencesRequest, ScanSequencesResultSuccess

        write_sidecar(
            str(script_copy.with_suffix(".gt.json")),
            str(script_copy),
            [GriptapeAnnotation("Write1", "output", "frames", "Sequence")],
        )
        render_node._refresh_dynamic_ports(str(script_copy))
        render_node.get_parameter_value.side_effect = {
            "script_path": str(script_copy),
            "nuke_executable": str(nuke_executable),
            "frame_start": 1,
            "frame_end": 2,
        }.get
        destination = script_copy.parent / "final"
        destination.mkdir()
        for number in (1, 2, 3):
            (destination / f"frame_{number:04}.png").write_bytes(b"old")
        render_node._resolve_sequence_output_path = MagicMock(return_value=(destination / "frame_####.png").as_posix())
        answer_config = answer_config_requests({})

        def handle_request(request: object) -> object:
            if isinstance(request, MakeDirectoryRequest):
                Path(request.path).mkdir(parents=True, exist_ok=True)
                return MakeDirectoryResultSuccess(result_details="created", created_path=request.path)
            if isinstance(request, ScanSequencesRequest):
                assert request.start_number is not None and request.end_number is not None
                first, last = request.start_number, request.end_number
                files = sorted(Path(request.path).parent.glob("frame_*.png"))
                entries = [
                    SequenceEntry(number=int(p.stem[-4:]), padded_number=p.stem[-4:], path=p.as_posix())
                    for p in files
                    if first <= int(p.stem[-4:]) <= last
                ]
                numbers = {entry.number for entry in entries}
                sequence = Sequence(
                    entries=entries,
                    first=min(numbers),
                    last=max(numbers),
                    discovered_first=min(numbers),
                    discovered_last=max(numbers),
                    padding=4,
                    pattern="frame_####.png",
                    directory=str(files[0].parent),
                    policy=MissingItemPolicy.SPLIT,
                    present_numbers=numbers,
                )
                return ScanSequencesResultSuccess(
                    result_details="scanned",
                    sequences=[sequence],
                    has_entries=True,
                    directory_had_matching_files=True,
                )
            if isinstance(request, WriteFileRequest):
                if scenario == "publication-failed":
                    return WriteFileResultFailure(
                        result_details="disk full", failure_reason=FileIOFailureReason.DISK_FULL
                    )
                path = Path(str(request.file_path))
                assert isinstance(request.content, bytes)
                path.write_bytes(request.content)
                return WriteFileResultSuccess(
                    result_details="written", final_file_path=path.as_posix(), bytes_written=len(request.content)
                )
            if isinstance(request, DeleteFileRequest):
                shutil.rmtree(str(request.path))
                return _deleted_file(request)
            return answer_config(request)

        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
        ):
            engine.handle_request.side_effect = handle_request

            def finish_run(_handle: str) -> JobResult:
                path = provider.return_value.submit.call_args.args[0].outputs["frames"].path
                for number in (1,) if scenario == "incomplete" else (1, 2):
                    (Path(path).parent / f"frame_{number:04}.png").write_bytes(b"new")
                if scenario == "nuke-failed":
                    return JobResult("handle", JobStatus.FAILED, 1, outputs={"frames": path})
                return JobResult("handle", JobStatus.SUCCEEDED, 0, outputs={"frames": path})

            provider.return_value.result.side_effect = finish_run
            render_node.process()

        staging_dir = Path(provider.return_value.submit.call_args.args[0].outputs["frames"].path).parent
        assert staging_dir != destination
        assert not staging_dir.exists()
        expected = b"new" if scenario == "complete" else b"old"
        assert (destination / "frame_0001.png").read_bytes() == expected
        assert (destination / "frame_0002.png").read_bytes() == expected
        assert (destination / "frame_0003.png").read_bytes() == b"old"
        if scenario == "complete":
            rendered = render_node.parameter_output_values.__setitem__.call_args.args[1]
            assert rendered.present_numbers == {1, 2}
            assert {Path(entry.path).parent for entry in rendered.entries} == {destination}
            render_node._handle_failure_exception.assert_not_called()
        else:
            render_node.parameter_output_values.__setitem__.assert_not_called()
            render_node._handle_failure_exception.assert_called_once()
            if scenario == "publication-failed":
                assert "disk full" in render_node._set_status_results.call_args.kwargs["result_details"]

    def test_forwards_provider_severity_and_omission_count(
        self, render_node: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        result = JobResult(
            "handle",
            JobStatus.FAILED,
            1,
            omitted_log_lines=37,
            stderr_diagnostics=[(logging.WARNING, "runner diagnostic"), (logging.ERROR, "ERROR: early diagnostic")],
            stdout_diagnostics=["progress"],
        )

        with caplog.at_level(logging.INFO, logger="griptape_nodes.nuke"):
            render_node._forward_runner_logs(result)

        assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
            (logging.INFO, "Nuke: progress"),
            (logging.WARNING, "Nuke (error): runner diagnostic"),
            (logging.ERROR, "Nuke (error): ERROR: early diagnostic"),
            (logging.WARNING, "Omitted 37 Nuke log lines."),
        ]

    @pytest.mark.parametrize("return_code", [0, 1])
    def test_forwards_both_streams_on_either_exit(
        self, render_node: Any, return_code: int, caplog: pytest.LogCaptureFixture
    ) -> None:
        from execution.provider import JobResult, JobStatus

        status = JobStatus.FAILED if return_code else JobStatus.SUCCEEDED
        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
            caplog.at_level(logging.INFO, logger="griptape_nodes"),
        ):
            engine.handle_request.side_effect = answer_config_requests({"nuke.empty_sidecar_is_error": False})
            provider.return_value.result.return_value = JobResult(
                "handle",
                status,
                return_code,
                stderr_diagnostics=[(logging.WARNING, "WARNING: runner diagnostic")],
                stdout_diagnostics=["script callback"],
            )
            render_node.process()

        assert "script callback" in caplog.text
        assert "runner diagnostic" in caplog.text
        assert "script callback" not in render_node._set_status_results.call_args.kwargs["result_details"]


class TestRenderPreflight:
    @pytest.mark.parametrize("action", ["render", "bake"])
    def test_knob_cache_fallback_requires_refresh_if_it_changes_a_saved_control_type(
        self, render_node: Any, script_copy: Path, action: str
    ) -> None:
        sidecar = script_copy.with_suffix(".gt.json")
        shutil.copyfile(FIXTURES / "constant_write.gt.json", sidecar)
        render_node._refresh_dynamic_ports(str(script_copy))
        control = next(param for param in render_node.parameters if param.name == "Bg_color")
        assert control.type == "float"
        contents = json.loads(sidecar.read_text(encoding="utf-8"))
        contents["knob_schema"]["nodes"] = []
        sidecar.write_text(json.dumps(contents), encoding="utf-8")

        with patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider:
            if action == "render":
                render_node.process()
                status = render_node._set_status_results.call_args.kwargs
                assert status["was_successful"] is False
                details = status["result_details"]
            else:
                result = render_node._save_baked_copy(MagicMock(), MagicMock())
                assert not result.success
                details = result.details

        provider.assert_not_called()
        assert "do not match the node's ports and controls" in details
        assert "Refresh UI" in details
        assert control in render_node.parameters and control.type == "float"

    @pytest.mark.parametrize("edit", ["rename", "change-role", "change-type", "remove"])
    def test_changed_sidecar_requires_refresh_before_launch(
        self, render_node: Any, script_copy: Path, edit: str
    ) -> None:
        sidecar = script_copy.with_suffix(".gt.json")
        write_sidecar(
            str(sidecar), str(script_copy), [GriptapeAnnotation("Write1", "output", "beauty", "ImageArtifact")]
        )
        render_node._refresh_dynamic_ports(str(script_copy))
        updated = {
            "rename": [GriptapeAnnotation("Write1", "output", "renamed", "ImageArtifact")],
            "change-role": [GriptapeAnnotation("Write1", "input", "beauty", "ImageArtifact")],
            "change-type": [GriptapeAnnotation("Write1", "output", "beauty", "Sequence")],
            "remove": [],
        }
        write_sidecar(str(sidecar), str(script_copy), updated[edit])

        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes"),
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
        ):
            render_node.process()

        provider.assert_not_called()
        render_node._write_scratch_file.assert_not_called()
        render_node._handle_failure_exception.assert_called_once()
        assert "Refresh UI" in render_node._set_status_results.call_args.kwargs["result_details"]

    @pytest.mark.parametrize("failure_connected", [True, False])
    def test_directory_failure_routes_to_failed_and_cleans_up(
        self, render_node: Any, script_copy: Path, failure_connected: bool
    ) -> None:
        render_node._handle_failure_exception = type(render_node)._handle_failure_exception.__get__(render_node)
        render_node.failure_output = MagicMock()
        render_node._has_outgoing_connections = MagicMock(return_value=failure_connected)
        write_sidecar(
            str(script_copy.with_suffix(".gt.json")),
            str(script_copy),
            [
                GriptapeAnnotation("Write1", "output", "image", "ImageArtifact"),
                GriptapeAnnotation("Write2", "output", "frames", "Sequence"),
            ],
        )
        render_node._refresh_dynamic_ports(str(script_copy))
        render_node._resolve_sequence_output_path = MagicMock(
            return_value=(script_copy.parent / "frames" / "frame_####.png").as_posix()
        )
        answer_config = answer_config_requests({})

        def handle_request(request: object) -> object:
            if isinstance(request, MakeDirectoryRequest):
                return MakeDirectoryResultFailure(
                    failure_reason=FileIOFailureReason.PERMISSION_DENIED, result_details="permission denied"
                )
            if isinstance(request, DeleteFileRequest):
                return _deleted_file(request)
            return answer_config(request)

        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination"),
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
        ):
            engine.handle_request.side_effect = handle_request
            if failure_connected:
                render_node.process()
            else:
                with pytest.raises(RuntimeError, match="permission denied"):
                    render_node.process()

        provider.assert_not_called()
        render_node._has_outgoing_connections.assert_called_once_with(render_node.failure_output)
        assert "permission denied" in render_node._set_status_results.call_args.kwargs["result_details"]
        assert any(isinstance(call.args[0], DeleteFileRequest) for call in engine.handle_request.call_args_list)


@pytest.mark.parametrize("action", ["open", "render", "bake"])
def test_panel_license_is_passed_to_each_action_without_writing_it_to_manifests(
    action: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nuke_executable: Path
) -> None:
    monkeypatch.delenv("FOUNDRY_LICENSE", raising=False)
    monkeypatch.delenv("foundry_LICENSE", raising=False)
    script = tmp_path / "comp.nk"
    script.touch()
    baked = tmp_path / "baked.nk"
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "nuke_executable": str(nuke_executable),
        "baked_script_path": str(baked),
    }.get
    secret = "test-panel-license"
    config_response = answer_config_requests({"nuke.empty_sidecar_is_error": False})
    secret_requests: list[GetSecretValueRequest] = []
    manifests: list[str] = []

    def handle_request(request: object) -> ResultPayload:
        if isinstance(request, GetSecretValueRequest):
            secret_requests.append(request)
            return GetSecretValueResultSuccess(value=secret, result_details="Found secret")
        return config_response(request)

    def start_process(command: list[str], **_kwargs: object) -> MagicMock:
        process = MagicMock(returncode=0)
        if action == "open":
            manifest_path = Path(command[-1]).with_name("overrides.json")
        else:
            manifest_path = Path(command[command.index("--manifest") + 1])
            outputs = {}
            if action == "bake":
                shutil.copyfile(FIXTURES / "constant_write.nk", baked)
                outputs["baked_script"] = baked.as_posix()
            Path(command[-1]).write_text(json.dumps({"succeeded": True, "outputs": outputs}), encoding="utf-8")
            _set_process_outcome(process, 0)
        manifests.append(manifest_path.read_text(encoding="utf-8"))
        return process

    with (
        patch.object(GriptapeNodes, "ConfigManager", side_effect=AssertionError("ConfigManager used")),
        patch.object(GriptapeNodes, "handle_request", side_effect=handle_request),
        patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider.version_output", return_value="Nuke 16.0v4\n"),
        patch("execution.direct.subprocess.Popen", side_effect=start_process) as launch,
    ):
        if action == "render":
            node.process()
            node._set_status_results.assert_called_once_with(
                was_successful=True, result_details="Script ran. No outputs were rendered."
            )
        else:
            button = node._open_in_nuke if action == "open" else node._save_baked_copy
            result = button(MagicMock(), MagicMock())
            assert result.success, result.details

    assert secret_requests == [GetSecretValueRequest(key="FOUNDRY_LICENSE", should_error_on_not_found=False)]
    assert launch.call_args.kwargs["env"]["foundry_LICENSE"] == secret
    assert len(manifests) == 1
    assert secret not in manifests[0]


@pytest.mark.parametrize(
    ("installation_license", "global_license", "process_license", "panel_license", "expected"),
    [
        pytest.param("studio", "global", "process", "panel", "studio", id="installation"),
        pytest.param(None, "global", "process", "panel", "global", id="global"),
        pytest.param(None, None, "process", "panel", "process", id="process"),
        pytest.param(None, None, None, "panel", "panel", id="panel"),
        pytest.param(None, None, None, None, None, id="optional"),
    ],
)
def test_foundry_license_precedence(
    monkeypatch: pytest.MonkeyPatch,
    installation_license: str | None,
    global_license: str | None,
    process_license: str | None,
    panel_license: str | None,
    expected: str | None,
) -> None:
    monkeypatch.delenv("FOUNDRY_LICENSE", raising=False)
    monkeypatch.delenv("foundry_LICENSE", raising=False)
    if process_license is not None:
        monkeypatch.setenv("foundry_LICENSE", process_license)
    installation_env = {"foundry_LICENSE": installation_license} if installation_license else {}
    global_env = {"foundry_LICENSE": global_license} if global_license else {}
    installation = NukeInstallation("Studio", "", env_overrides=installation_env)
    config_response = answer_config_requests({"nuke.env": global_env})
    lookup_secret = MagicMock(return_value=GetSecretValueResultSuccess(value=panel_license, result_details=""))

    def handle_request(request: object) -> ResultPayload:
        return lookup_secret(request) if isinstance(request, GetSecretValueRequest) else config_response(request)

    with patch.object(GriptapeNodes, "handle_request", side_effect=handle_request):
        env = _make_node()._build_env(installation)

    assert env.get("foundry_LICENSE") == expected
    assert lookup_secret.call_count == int(not (installation_license or global_license or process_license))


@pytest.mark.parametrize(
    ("installation_env", "global_env", "process_env", "expected"),
    [
        ({"FOUNDRY_LICENSE": "studio"}, {"foundry_license": "global"}, {"FOUNDRY_LICENSE": "process"}, "studio"),
        ({}, {"FOUNDRY_LICENSE": "global"}, {"FOUNDRY_LICENSE": "process"}, "global"),
        ({}, {}, {"FOUNDRY_LICENSE": "process"}, "process"),
        ({}, {}, {}, "panel"),
    ],
    ids=["installation", "global", "process", "panel"],
)
def test_windows_merges_licence_key_case_before_applying_precedence(
    installation_env: dict[str, str], global_env: dict[str, str], process_env: dict[str, str], expected: str
) -> None:
    installation = NukeInstallation("Studio", "", env_overrides=installation_env)
    config = answer_config_requests({"nuke.env": global_env})

    def handle_request(request: object) -> ResultPayload:
        if isinstance(request, GetSecretValueRequest):
            return GetSecretValueResultSuccess(value="panel", result_details="")
        return config(request)

    with (
        patch("nuke_nodes.nuke_script_node.os", SimpleNamespace(name="nt", environ=process_env)),
        patch.object(GriptapeNodes, "handle_request", side_effect=handle_request),
    ):
        env = _make_node()._build_env(installation)

    assert env == {"foundry_LICENSE": expected}


def test_posix_preserves_the_case_of_configured_environment_keys() -> None:
    config = answer_config_requests({"nuke.env": {"FOUNDRY_LICENSE": "global"}})
    process_env = {"foundry_LICENSE": "process"}

    with (
        patch("nuke_nodes.nuke_script_node.os", SimpleNamespace(name="posix", environ=process_env)),
        patch.object(GriptapeNodes, "handle_request", side_effect=config),
    ):
        env = _make_node()._build_env(None)

    assert env == {"foundry_LICENSE": "process", "FOUNDRY_LICENSE": "global"}


@dataclass(frozen=True, kw_only=True)
class HeadlessLaunchCase:
    expected_prefix: tuple[str, ...]
    expected_profile: str
    launch_mode: str | None = None
    launch_args: str = ""
    use_override: bool = False


def _set_process_outcome(process: MagicMock, return_code: int, stderr: str = "") -> None:
    process.stdout = StringIO()
    process.stderr = StringIO(stderr)
    process.wait.return_value = return_code
    process.returncode = return_code


def _confirm_runner_completion(launch: MagicMock, outputs: dict[str, str], *, succeeded: bool = True) -> None:
    def finish() -> int:
        Path(launch.call_args.args[0][-1]).write_text(
            json.dumps({"succeeded": succeeded, "outputs": outputs}), encoding="utf-8"
        )
        return 0

    _set_process_outcome(launch.return_value, 0)
    launch.return_value.wait.side_effect = finish


@pytest.mark.parametrize("action", ["render", "bake"])
@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            HeadlessLaunchCase(
                launch_mode="direct",
                use_override=True,
                expected_prefix=("{root}/override.exe",),
                expected_profile="global",
            ),
            id="override-beats-direct",
        ),
        pytest.param(
            HeadlessLaunchCase(
                launch_mode="rez",
                launch_args="nuke-16",
                use_override=True,
                expected_prefix=("{root}/override.exe",),
                expected_profile="global",
            ),
            id="override-beats-rez",
        ),
        pytest.param(
            HeadlessLaunchCase(
                launch_mode="custom",
                launch_args="studio-launch --nuke",
                use_override=True,
                expected_prefix=("{root}/override.exe",),
                expected_profile="global",
            ),
            id="override-beats-custom",
        ),
        pytest.param(
            HeadlessLaunchCase(
                launch_mode="direct", expected_prefix=("{root}/selected Nuke.exe",), expected_profile="studio"
            ),
            id="selected-direct",
        ),
        pytest.param(
            HeadlessLaunchCase(
                launch_mode="rez",
                launch_args="nuke-16",
                expected_prefix=("rez-env", "nuke-16", "--", "nuke"),
                expected_profile="studio",
            ),
            id="selected-rez",
        ),
        pytest.param(
            HeadlessLaunchCase(
                launch_mode="custom",
                launch_args="studio-launch --nuke",
                expected_prefix=("studio-launch", "--nuke"),
                expected_profile="studio",
            ),
            id="selected-custom-wrapper",
        ),
        pytest.param(
            HeadlessLaunchCase(
                launch_mode="custom", expected_prefix=("{root}/selected Nuke.exe",), expected_profile="studio"
            ),
            id="selected-custom-direct",
        ),
        pytest.param(
            HeadlessLaunchCase(expected_prefix=("{root}/global.exe",), expected_profile="global"), id="global-fallback"
        ),
    ],
)
def test_headless_launch_uses_the_winning_configuration(
    action: str, case: HeadlessLaunchCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an override, selected installation, or global fallback.
    script = tmp_path / "comp.nk"
    baked = tmp_path / "baked.nk"
    selected = tmp_path / "selected Nuke.exe"
    fallback = tmp_path / "global.exe"
    override = tmp_path / "override.exe"
    for path in (script, fallback, override):
        path.touch()
    if not case.launch_args:
        selected.touch()
    plugin_path = str(tmp_path / "plugins")
    monkeypatch.setenv("foundry_LICENSE", "test-license")
    monkeypatch.setenv("NUKE_PATH", str(tmp_path / "inherited"))
    monkeypatch.setenv("PYTHONPATH", "engine-python-path")
    monkeypatch.setenv("PYTHONHOME", "engine-python-home")
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.delenv("NUKE_TEST_STUDIO_ONLY", raising=False)
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "baked_script_path": str(baked),
        "nuke_installation": "Studio Nuke" if case.launch_mode else "(none configured)",
        "nuke_executable": str(override) if case.use_override else "",
    }.get
    config = {
        "nuke.empty_sidecar_is_error": False,
        "nuke.executable": str(fallback),
        "nuke.env": {"NUKE_TEST_PROFILE": "global", "PYTHONHOME": "studio-python-home"},
        "nuke.nuke_path": [plugin_path],
        "nuke.installations": {
            "Studio Nuke": {
                "executable_path": "" if case.launch_args else str(selected),
                "launch_mode": case.launch_mode,
                "launch_args": case.launch_args,
                "env_overrides": {"NUKE_TEST_PROFILE": "studio", "NUKE_TEST_STUDIO_ONLY": "enabled"},
            },
        }
        if case.launch_mode
        else {},
    }
    expected_prefix = [
        str(tmp_path / arg.removeprefix("{root}/")) if arg.startswith("{root}/") else arg
        for arg in case.expected_prefix
    ]
    runner = "runner.py" if action == "render" else "baker.py"

    with (
        patch.object(GriptapeNodes, "ConfigManager", side_effect=AssertionError("ConfigManager used")),
        patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests(config)),
        patch("execution.installations.auto_discover_installations", return_value=[]),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        outputs = {}
        if action == "bake":
            shutil.copyfile(FIXTURES / "constant_write.nk", baked)
            outputs["baked_script"] = baked.as_posix()
        _confirm_runner_completion(launch, outputs)

        # When the artist renders or bakes the script.
        if action == "render":
            errors = node.validate_before_node_run()
            assert errors is None
            node.process()
            node._set_status_results.assert_called_once_with(
                was_successful=True, result_details="Script ran. No outputs were rendered."
            )
        else:
            result = node._save_baked_copy(MagicMock(), MagicMock())
            assert result.success, result.details

    # Then the runner and environment come from the winning selection.
    launch.assert_called_once()
    argv = launch.call_args.args[0]
    assert argv[: len(expected_prefix) + 1] == [*expected_prefix, "-t"]
    assert Path(argv[len(expected_prefix) + 1]).name == runner
    env = launch.call_args.kwargs["env"]
    assert env["NUKE_TEST_PROFILE"] == case.expected_profile
    assert env.get("NUKE_TEST_STUDIO_ONLY") == ("enabled" if case.expected_profile == "studio" else None)
    assert env["foundry_LICENSE"] == "test-license"
    assert env["NUKE_PATH"] == plugin_path
    assert env["QT_QPA_PLATFORM"] == "offscreen"
    assert "PYTHONPATH" not in env
    assert env["PYTHONHOME"] == "studio-python-home"


@pytest.mark.parametrize("action", ["validate", "render", "open", "bake"])
def test_invalid_installation_config_blocks_launch_even_when_another_entry_is_selected(
    tmp_path: Path, action: str
) -> None:
    script = tmp_path / "comp.nk"
    executable = tmp_path / "Nuke.exe"
    script.touch()
    executable.touch()
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "baked_script_path": str(tmp_path / "baked.nk"),
        "nuke_installation": "Studio Nuke",
    }.get
    installations: dict[str, dict[str, Any]] = {"Studio Nuke": {"executable_path": str(executable)}}
    config = {
        "nuke.empty_sidecar_is_error": False,
        "nuke.executable": str(executable),
        "nuke.installations": installations,
    }

    with (
        patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests(config)),
        patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
    ):
        if action == "render":
            errors = node.validate_before_node_run()
            assert errors is None
        installations["Broken Nuke"] = {"launch_mode": "custom", "launch_args": ["nuke-16"]}

        if action == "validate":
            errors = node.validate_before_node_run()
            assert errors is not None and len(errors) == 1
            assert isinstance(errors[0], ValueError)
            message = str(errors[0])
        elif action == "render":
            node.process()
            node._set_status_results.assert_called_once()
            assert node._set_status_results.call_args.kwargs["was_successful"] is False
            message = node._set_status_results.call_args.kwargs["result_details"]
            node._handle_failure_exception.assert_called_once()
        else:
            button_callback = node._open_in_nuke if action == "open" else node._save_baked_copy
            result = button_callback(MagicMock(), MagicMock())
            assert not result.success
            assert not result.altered_workflow_state
            message = result.details

    assert _INSTALLATION_ERROR in message
    assert '"launch_args": "nuke-16"' in message
    provider.assert_not_called()
    provider.launch_gui.assert_not_called()


def test_invalid_installation_config_blocks_global_fallback_without_a_selected_version(tmp_path: Path) -> None:
    script = tmp_path / "comp.nk"
    executable = tmp_path / "Nuke.exe"
    script.touch()
    executable.touch()
    node = _make_node()
    node.get_parameter_value.side_effect = {"script_path": str(script), "nuke_installation": "(none configured)"}.get
    config = {
        "nuke.executable": str(executable),
        "nuke.installations": {"Broken Nuke": {"launch_args": ["nuke-16"]}},
    }

    with patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests(config)):
        errors = node.validate_before_node_run()

    assert errors is not None and len(errors) == 1
    assert _INSTALLATION_ERROR in str(errors[0])


@pytest.mark.parametrize("action", ["render", "open", "bake"])
def test_explicit_executable_override_bypasses_invalid_installations(tmp_path: Path, action: str) -> None:
    script = tmp_path / "comp.nk"
    executable = tmp_path / "Nuke.exe"
    baked = tmp_path / "baked.nk"
    script.touch()
    executable.touch()
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "baked_script_path": str(baked),
        "nuke_installation": "Broken Nuke",
        "nuke_executable": str(executable),
    }.get
    config = {
        "nuke.empty_sidecar_is_error": False,
        "nuke.installations": {"Broken Nuke": {"executable_path": False}},
    }

    with (
        patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests(config)),
        patch("nuke_nodes.nuke_script_node.get_plugin_path", return_value=tmp_path),
        patch("nuke_nodes.nuke_script_node._start_headless_job") as headless,
        patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider.version_output", return_value="Nuke 16.0v4\n"),
        patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider.launch_gui") as gui,
    ):
        outputs: dict[str, str] = {}
        if action == "bake":
            shutil.copyfile(FIXTURES / "constant_write.nk", baked)
            outputs["baked_script"] = baked.as_posix()
        headless.return_value = JobResult("handle", JobStatus.SUCCEEDED, 0, outputs=outputs)
        if action == "render":
            errors = node.validate_before_node_run()
            assert errors is None
            node.process()
        else:
            button_callback = node._open_in_nuke if action == "open" else node._save_baked_copy
            result = button_callback(MagicMock(), MagicMock())
            assert result.success, result.details

    if action == "open":
        gui.assert_called_once()
        assert gui.call_args.args[0][0] == str(executable)
    else:
        headless.assert_called_once()
        assert headless.call_args.args[0].prefix == (str(executable),)


@pytest.mark.parametrize("action", ["render", "bake"])
def test_missing_override_stops_headless_launch_with_valid_fallbacks(tmp_path: Path, action: str) -> None:
    script, selected, fallback = (tmp_path / name for name in ("comp.nk", "selected.exe", "fallback.exe"))
    for path in (script, selected, fallback):
        path.touch()
    missing = tmp_path / "missing.exe"
    expected_error = f"Nuke executable not found: {missing}"
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "baked_script_path": str(tmp_path / "baked.nk"),
        "nuke_installation": "Studio Nuke",
        "nuke_executable": str(missing),
    }.get
    config = {
        "nuke.empty_sidecar_is_error": False,
        "nuke.executable": str(fallback),
        "nuke.installations": {"Studio Nuke": {"executable_path": str(selected)}},
    }
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[]),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)

        if action == "render":
            errors = node.validate_before_node_run()
            assert errors is not None
            assert [str(error) for error in errors] == [expected_error]
            node.process()
            node._set_status_results.assert_called_once_with(
                was_successful=False, result_details=f"FAILURE: {expected_error}"
            )
            node._handle_failure_exception.assert_called_once()
        else:
            result = node._save_baked_copy(MagicMock(), MagicMock())
            assert not result.success
            assert result.details == expected_error

    launch.assert_not_called()


def test_render_routes_to_failed_when_executable_disappears_after_validation(tmp_path: Path) -> None:
    # Given a valid launch and a connected Failed output.
    script = tmp_path / "comp.nk"
    executable = tmp_path / "Nuke.exe"
    script.touch()
    executable.touch()
    node = _make_node()
    node.get_parameter_value.side_effect = {"script_path": str(script), "nuke_executable": str(executable)}.get
    node._handle_failure_exception = type(node)._handle_failure_exception.__get__(node)
    node.failure_output = MagicMock()
    node._has_outgoing_connections = MagicMock(return_value=True)
    config = answer_config_requests({"nuke.empty_sidecar_is_error": False})

    with (
        patch.object(GriptapeNodes, "handle_request", side_effect=config),
        patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
    ):
        errors = node.validate_before_node_run()
        assert errors is None

        # When the executable disappears before rendering starts.
        executable.unlink()
        node.process()

    # Then Status reports the cause and the Failed path handles it without starting Nuke.
    node._set_status_results.assert_called_once_with(
        was_successful=False, result_details=f"FAILURE: Nuke executable not found: {executable}"
    )
    node._has_outgoing_connections.assert_called_once_with(node.failure_output)
    provider.assert_not_called()


def test_render_reports_unsupported_launch_mode(tmp_path: Path) -> None:
    script = tmp_path / "comp.nk"
    script.touch()
    node = _make_node()
    node.get_parameter_value.side_effect = {"script_path": str(script), "nuke_installation": "Studio Nuke"}.get
    config = answer_config_requests(
        {
            "nuke.empty_sidecar_is_error": False,
            "nuke.installations": {"Studio Nuke": {"launch_mode": "shotgrid_flow"}},
        }
    )

    with (
        patch.object(GriptapeNodes, "handle_request", side_effect=config),
        patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
    ):
        node.process()

    node._set_status_results.assert_called_once_with(
        was_successful=False, result_details="FAILURE: ShotGrid/Flow launcher not yet implemented"
    )
    node._handle_failure_exception.assert_called_once()
    provider.assert_not_called()


@pytest.mark.parametrize("action", ["render", "bake"])
@pytest.mark.parametrize("source", ["override", "global", "selected-direct", "selected-custom"])
def test_headless_direct_launch_rejects_relative_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, source: str
) -> None:
    script = tmp_path / "comp.nk"
    script.touch()
    (tmp_path / "Nuke.exe").touch()
    monkeypatch.chdir(tmp_path)
    selected = source.startswith("selected")
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "baked_script_path": str(tmp_path / "baked.nk"),
        "nuke_installation": "Studio" if selected else "",
        "nuke_executable": "Nuke.exe" if source == "override" else "",
    }.get
    config = {
        "nuke.empty_sidecar_is_error": False,
        "nuke.executable": "Nuke.exe",
        "nuke.installations": {
            "Studio": {
                "executable_path": "Nuke.exe",
                "launch_mode": "custom" if source.endswith("custom") else "direct",
            }
        },
    }
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[]),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)

        if action == "render":
            errors = node.validate_before_node_run()
            assert errors is not None and len(errors) == 1
            assert isinstance(errors[0], ValueError)
            assert "absolute path" in str(errors[0])
            node.process()
            node._set_status_results.assert_called_once_with(
                was_successful=False, result_details=f"FAILURE: {errors[0]}"
            )
            node._handle_failure_exception.assert_called_once()
        else:
            result = node._save_baked_copy(MagicMock(), MagicMock())
            assert not result.success
            assert "absolute path" in result.details
            assert "Nuke.exe" in result.details

    launch.assert_not_called()


@pytest.mark.parametrize("action", ["render", "bake"])
def test_manifest_setup_failure_is_reported_by_the_node(tmp_path: Path, action: str) -> None:
    script = tmp_path / "comp.nk"
    script.touch()
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "baked_script_path": str(tmp_path / "baked.nk"),
        "nuke_executable": str(script),
    }.get
    with (
        patch.object(
            GriptapeNodes, "handle_request", side_effect=answer_config_requests({"nuke.empty_sidecar_is_error": False})
        ),
        patch("execution.direct.tempfile.NamedTemporaryFile", side_effect=OSError("temporary filesystem full")),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        if action == "render":
            node.process()
            status = node._set_status_results.call_args.kwargs
            assert status["was_successful"] is False
            message = status["result_details"]
            node._handle_failure_exception.assert_called_once()
        else:
            result = node._save_baked_copy(MagicMock(), MagicMock())
            assert not result.success
            message = result.details

    assert "Could not write Nuke job manifest" in message
    assert "temporary filesystem full" in message
    launch.assert_not_called()


@pytest.mark.parametrize("error_number", [errno.ENOENT, errno.EACCES], ids=["missing", "permission-denied"])
def test_save_baked_copy_reports_why_the_wrapper_could_not_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_number: int
) -> None:
    script = tmp_path / "comp.nk"
    script.touch()
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "baked_script_path": str(tmp_path / "baked.nk"),
        "nuke_installation": "Studio",
    }.get
    config = {"nuke.installations": {"Studio": {"executable_path": "", "launch_mode": "rez"}}}
    message = os.strerror(error_number)
    monkeypatch.setattr("execution.direct.tempfile.tempdir", str(tmp_path))
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.installations.auto_discover_installations", return_value=[]),
        patch("execution.direct.subprocess.Popen", side_effect=OSError(error_number, message)) as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)

        result = node._save_baked_copy(MagicMock(), MagicMock())

    assert not result.success
    assert not result.altered_workflow_state
    assert "rez-env" in result.details
    assert message in result.details
    launch.assert_called_once()
    assert list(tmp_path.glob("*.json")) == []


@pytest.mark.parametrize(
    ("outputs", "diagnostic"),
    [
        pytest.param(None, "did not write an output manifest", id="wrapper-did-not-run-nuke"),
        pytest.param({}, "did not confirm a saved copy", id="missing-baked-script"),
        pytest.param({"baked_script": " "}, "did not confirm a saved copy", id="blank-baked-script"),
    ],
)
def test_save_baked_copy_requires_runner_confirmation(
    tmp_path: Path, outputs: dict[str, str] | None, diagnostic: str
) -> None:
    script = tmp_path / "comp.nk"
    script.touch()
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "baked_script_path": str(tmp_path / "baked.nk"),
        "nuke_installation": "Studio",
    }.get
    config = {"nuke.installations": {"Studio": {"executable_path": "", "launch_mode": "rez"}}}
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests(config)

        if outputs is None:
            _set_process_outcome(launch.return_value, 0)
        else:
            _confirm_runner_completion(launch, outputs)

        result = node._save_baked_copy(MagicMock(), MagicMock())

    assert not result.success
    assert not result.altered_workflow_state
    assert diagnostic in result.details


@pytest.mark.parametrize("action", ["render", "bake"])
def test_headless_runner_failure_appends_logs_without_extra_punctuation(
    action: str, script_copy: Path, nuke_executable: Path
) -> None:
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script_copy),
        "nuke_executable": str(nuke_executable),
        "baked_script_path": str(script_copy.with_name("baked.nk")),
    }.get
    config = {"nuke.empty_sidecar_is_error": False}
    expected = "Nuke runner reported failure.\nERROR: Could not load the script"
    with (
        patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests(config)),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        _confirm_runner_completion(launch, {}, succeeded=False)
        launch.return_value.stderr = StringIO("ERROR: Could not load the script\n")

        if action == "render":
            node.process()
            node._set_status_results.assert_called_once_with(
                was_successful=False, result_details=f"FAILURE: {expected}"
            )
        else:
            result = node._save_baked_copy(MagicMock(), MagicMock())
            assert not result.success
            assert result.details == expected


def test_save_baked_copy_reports_a_nonzero_exit_separately_from_launch_failure(tmp_path: Path) -> None:
    script = tmp_path / "comp.nk"
    executable = tmp_path / "Nuke.exe"
    script.touch()
    executable.touch()
    node = _make_node()
    node.get_parameter_value.side_effect = {
        "script_path": str(script),
        "nuke_executable": str(executable),
        "baked_script_path": str(tmp_path / "baked.nk"),
    }.get
    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = answer_config_requests({})
        _set_process_outcome(launch.return_value, 2, "Could not bake script")

        result = node._save_baked_copy(MagicMock(), MagicMock())

    assert not result.success
    assert result.details == "Bake failed (exit 2):\nCould not bake script"
    launch.assert_called_once()


@pytest.fixture
def nuke_executable(tmp_path: Path) -> Path:
    executable = tmp_path / "Nuke16.0.exe"
    executable.touch()
    return executable


class TestProcess:
    @pytest.mark.parametrize(
        ("frame_start", "frame_end", "expected_range"),
        [
            (0, 5, [0, 5]),
            (-5, 0, [-5, 0]),
            (None, 1005, [1001, 1005]),
            (1000, None, [1000, 1001]),
            ("", 1005, [1001, 1005]),
            (1000, "", [1000, 1001]),
        ],
        ids=["zero-start", "zero-end", "unset-start", "unset-end", "blank-start", "blank-end"],
    )
    def test_manifest_preserves_explicit_frames_and_defaults_unset_frames(
        self,
        tmp_path: Path,
        nuke_executable: Path,
        frame_start: int | str | None,
        frame_end: int | str | None,
        expected_range: list[int],
    ) -> None:
        from execution.provider import JobResult, JobStatus

        nk_file = tmp_path / "test.nk"
        nk_file.touch()
        node = _make_node()
        node.get_parameter_value = MagicMock(
            side_effect={
                "script_path": str(nk_file),
                "nuke_executable": str(nuke_executable),
                "frame_start": frame_start,
                "frame_end": frame_end,
            }.get
        )

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as mock_provider,
            patch.object(
                GriptapeNodes,
                "handle_request",
                side_effect=answer_config_requests({"nuke.empty_sidecar_is_error": False}),
            ),
        ):
            provider = mock_provider.return_value
            provider.submit.return_value = "handle-123"
            provider.result.return_value = JobResult(handle="handle-123", status=JobStatus.SUCCEEDED, return_code=0)

            node.process()

        provider.submit.assert_called_once()
        manifest = provider.submit.call_args.args[0]
        assert manifest.frame_range == expected_range

    def test_sets_success_status_on_zero_return_code(self, tmp_path: Path, nuke_executable: Path) -> None:
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        annotations = [GriptapeAnnotation(node_name="Write1", role="output", gt_name="result", gt_type="ImageArtifact")]

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": str(nuke_executable),
                "frame_start": 1001,
                "frame_end": 1001,
            }.get(name)
        )

        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), annotations)
        node._refresh_dynamic_ports(str(nk_file))
        out_file = tmp_path / "out.png"
        out_file.write_bytes(b"rendered")
        fake_result = JobResult(
            handle="handle-123",
            status=JobStatus.SUCCEEDED,
            return_code=0,
            outputs={"result": str(out_file)},
        )

        mock_dest_cls = _mock_project_file_destination("http://static/out.png")
        mock_file = MagicMock()
        mock_file.read_bytes.return_value = b"\x89PNG"

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as MockGT,
            patch("nuke_nodes.nuke_script_node.File", return_value=mock_file),
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
        ):
            write_result = MagicMock(spec=WriteFileResultSuccess)
            write_result.final_file_path = out_file.as_posix()

            answer_config = answer_config_requests({})

            def handle_request(request: object) -> object:
                if isinstance(request, DeleteFileRequest):
                    return _deleted_file(request)
                if isinstance(request, WriteFileRequest):
                    return write_result
                return answer_config(request)

            MockGT.handle_request.side_effect = handle_request
            instance = MockProvider.return_value
            instance.submit.return_value = "handle-123"
            instance.result.return_value = fake_result

            node.process()

        node._set_status_results.assert_called_once_with(was_successful=True, result_details="Render complete.")
        node._handle_failure_exception.assert_not_called()

    def test_nonzero_return_code_keeps_diagnostic_at_warning_level(
        self, tmp_path: Path, nuke_executable: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from execution.provider import JobResult, JobStatus

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": str(nuke_executable),
                "frame_start": 1001,
                "frame_end": 1001,
            }.get(name)
        )

        fake_result = JobResult(
            handle="handle-456",
            status=JobStatus.FAILED,
            return_code=1,
            stderr_tail=["Error: missing licence"],
            stderr_diagnostics=[(logging.INFO, "Error: missing licence")],
            outputs={},
        )

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as MockGT,
            caplog.at_level(logging.WARNING, logger="griptape_nodes.nuke"),
        ):
            MockGT.handle_request.side_effect = answer_config_requests({"nuke.empty_sidecar_is_error": False})
            instance = MockProvider.return_value
            instance.submit.return_value = "handle-456"
            instance.result.return_value = fake_result

            node.process()

        call_kwargs = node._set_status_results.call_args.kwargs
        assert call_kwargs["was_successful"] is False
        assert "1" in call_kwargs["result_details"]
        assert "Error: missing licence" not in caplog.text
        assert "Error: missing licence" in call_kwargs["result_details"]
        node._handle_failure_exception.assert_called_once()

    def test_applies_zero_float_knob_override(self, tmp_path: Path, nuke_executable: Path) -> None:
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import ExposedKnob

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        ek = ExposedKnob(
            source_node="Grade1",
            knob_ref="Grade1.multiply",
            target_node="Grade1",
            target_knob="multiply",
            param_name="Grade1_multiply",
            knob_type="AColor_Knob",
        )
        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), [], [ek])
        node._refresh_dynamic_ports(str(nk_file))

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": str(nuke_executable),
                "frame_start": 1001,
                "frame_end": 1001,
                "Grade1_multiply": 0.0,
            }.get(name)
        )

        fake_result = JobResult(
            handle="handle-789",
            status=JobStatus.SUCCEEDED,
            return_code=0,
            outputs={},
        )

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as MockGT,
        ):
            MockGT.handle_request.side_effect = answer_config_requests({"nuke.empty_sidecar_is_error": False})
            instance = MockProvider.return_value
            instance.submit.return_value = "handle-789"
            instance.result.return_value = fake_result

            node.process()

        manifest = instance.submit.call_args.args[0]
        assert len(manifest.knob_overrides) == 1
        assert manifest.knob_overrides[0].node == "Grade1"
        assert manifest.knob_overrides[0].knob == "multiply"
        assert manifest.knob_overrides[0].value == pytest.approx(0.0)

    def test_mid_loop_failure_still_cleans_up_earlier_files(self, tmp_path: Path, nuke_executable: Path) -> None:
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        annotations = [
            GriptapeAnnotation(node_name="Write1", role="output", gt_name="out1", gt_type="ImageArtifact"),
            GriptapeAnnotation(node_name="Write2", role="output", gt_name="out2", gt_type="ImageArtifact"),
        ]
        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": str(nuke_executable),
                "frame_start": 1001,
                "frame_end": 1001,
            }.get(name)
        )

        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), annotations)
        node._refresh_dynamic_ports(str(nk_file))
        resolve_path_1 = "/fake/temp/out1_resolve.png"
        canonical_path_1 = "/fake/temp/out1_canonical.png"
        dest1, dest2 = MagicMock(), MagicMock()
        dest1.resolve.return_value = resolve_path_1
        dest2.resolve.return_value = "/fake/temp/out2_resolve.png"
        mock_dest_cls = MagicMock()
        mock_dest_cls.from_situation.side_effect = [dest1, dest2]

        write_success = MagicMock(spec=WriteFileResultSuccess)
        write_success.final_file_path = canonical_path_1
        write_failure = MagicMock(spec=WriteFileResultFailure)

        call_count = {"n": 0}
        answer_config = answer_config_requests({})

        def handle_request_side_effect(request: object) -> object:
            if isinstance(request, WriteFileRequest):
                call_count["n"] += 1
                return write_success if call_count["n"] == 1 else write_failure
            if isinstance(request, DeleteFileRequest):
                return _deleted_file(request)
            return answer_config(request)

        with (
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as MockGT,
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider"),
        ):
            MockGT.handle_request.side_effect = handle_request_side_effect

            with pytest.raises(RuntimeError):
                node.process()

        delete_calls = [c for c in MockGT.handle_request.call_args_list if isinstance(c.args[0], DeleteFileRequest)]
        deleted_paths = {c.args[0].path for c in delete_calls}
        assert canonical_path_1 in deleted_paths
        assert resolve_path_1 not in deleted_paths


class TestResolveNodeOutputPath:
    """Output destinations come from the project's node-output situation, resolved without a write."""

    def test_single_file_output_is_pinned_to_the_first_version_under_the_node_directory(self) -> None:
        mock_dest_cls = _mock_project_file_destination(resolved_path="/proj/outputs/NukeScriptNode1/beauty_v001.exr")

        with patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls):
            path = _make_node()._resolve_node_output_path("beauty", ".exr")

        assert path == "/proj/outputs/NukeScriptNode1/beauty_v001.exr"
        mock_dest_cls.from_situation.assert_called_once_with(
            "beauty.exr", "save_node_output", sub_dirs="NukeScriptNode1", _index=1
        )
        mock_dest_cls.from_situation.return_value.write_bytes.assert_not_called()

    def test_windows_separators_are_normalised_for_nuke(self) -> None:
        mock_dest_cls = _mock_project_file_destination(resolved_path="C:\\proj\\outputs\\beauty_v001.exr")

        with patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls):
            path = _make_node()._resolve_node_output_path("beauty", ".exr")

        assert path == "C:/proj/outputs/beauty_v001.exr"

    def test_sequence_output_is_a_directory_beside_the_single_file_name(self) -> None:
        mock_dest_cls = _mock_project_file_destination(resolved_path="/proj/outputs/NukeScriptNode1/frames_v001.png")

        with patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls):
            sequence = _make_node()._resolve_sequence_output_path("frames")

        assert sequence == "/proj/outputs/NukeScriptNode1/frames_v001/frame_####.png"


@pytest.mark.parametrize("connected", [False, True], ids=["unconnected", "connected"])
@pytest.mark.parametrize("failure", ["startup", "missing-completion", "runner-failure"])
def test_render_launcher_failure_updates_status_and_cleans_up_scratch_file(
    tmp_path: Path, connected: bool, failure: str
) -> None:
    # Given a wrapper-only installation and a render that needs a scratch file.
    script = tmp_path / "comp.nk"
    script.touch()
    scratch_file = tmp_path / "scratch.png"
    node = _make_node()
    write_sidecar(
        str(script.with_suffix(".gt.json")),
        str(script),
        [GriptapeAnnotation(node_name="Write1", role="output", gt_name="image", gt_type="ImageArtifact")],
    )
    node._refresh_dynamic_ports(str(script))
    node.get_parameter_value.side_effect = {"script_path": str(script), "nuke_installation": "Studio"}.get
    node.failure_output = MagicMock()
    node._has_outgoing_connections = MagicMock(return_value=connected)
    node._handle_failure_exception = NukeScriptNode._handle_failure_exception.__get__(node)
    config = {"nuke.installations": {"Studio": {"executable_path": "", "launch_mode": "rez"}}}
    diagnostic = {
        "startup": "Could not start Nuke launcher 'rez-env'",
        "missing-completion": "did not write an output manifest",
        "runner-failure": "Nuke runner reported failure",
    }[failure]
    destination = _mock_project_file_destination(resolved_path=str(scratch_file))
    config_response = answer_config_requests(config)

    def handle_request(
        request: GetConfigValueRequest | GetSecretValueRequest | WriteFileRequest | DeleteFileRequest,
    ) -> ResultPayload:
        if isinstance(request, (GetConfigValueRequest, GetSecretValueRequest)):
            return config_response(request)
        if isinstance(request, WriteFileRequest):
            scratch_file.touch()
            return WriteFileResultSuccess(
                final_file_path=str(scratch_file), bytes_written=0, result_details="Wrote scratch file"
            )
        path = request.path
        assert path is not None
        Path(path).unlink()
        return DeleteFileResultSuccess(
            deleted_path=path,
            was_directory=False,
            deleted_paths=[path],
            outcome=DeletionOutcome.PERMANENTLY_DELETED,
            result_details="Deleted scratch file",
        )

    with (
        patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine,
        patch("nuke_nodes.nuke_script_node.ProjectFileDestination", destination),
        patch("execution.direct.subprocess.Popen") as launch,
    ):
        engine.handle_request.side_effect = handle_request
        if failure == "startup":
            launch.side_effect = FileNotFoundError("rez-env is unavailable")
        elif failure == "missing-completion":
            _set_process_outcome(launch.return_value, 0)
        else:
            _confirm_runner_completion(launch, {}, succeeded=False)

        # When the wrapper fails to start or fails to confirm completion.
        if connected:
            node.process()
        else:
            with pytest.raises((OSError, RuntimeError), match=diagnostic):
                node.process()

    # Then the node records failure and deletes the scratch file either way.
    assert node._set_status_results.call_args.kwargs["was_successful"] is False
    assert diagnostic in node._set_status_results.call_args.kwargs["result_details"]
    node._has_outgoing_connections.assert_called_once_with(node.failure_output)
    launch.assert_called_once()
    assert not scratch_file.exists()


class TestSaveBakedCopy:
    @pytest.mark.parametrize(
        ("state", "expected_message"),
        [
            pytest.param("wrong-path", "reported a different destination", id="wrong-path"),
            pytest.param("missing", "did not produce a nonempty file", id="missing-file"),
            pytest.param("empty", "did not produce a nonempty file", id="empty-file"),
            pytest.param("directory", "did not produce a nonempty file", id="directory"),
            pytest.param("saved", "Baked copy saved", id="valid-file"),
        ],
    )
    def test_bake_requires_a_nonempty_file_at_the_confirmed_destination(
        self, script_copy: Path, nuke_executable: Path, state: str, expected_message: str
    ) -> None:
        # Given a bake destination and a runner that reports success.
        baked = script_copy.with_name("baked.nk")
        reported = baked
        if state == "wrong-path":
            shutil.copyfile(script_copy, baked)
            reported = script_copy.with_name("wrong.nk")
            shutil.copyfile(script_copy, reported)
        elif state == "empty":
            baked.touch()
        elif state == "directory":
            baked.mkdir()
        elif state == "saved":
            shutil.copyfile(script_copy, baked)

        node = _make_node()
        node.get_parameter_value.side_effect = {
            "script_path": str(script_copy),
            "nuke_executable": str(nuke_executable),
            "baked_script_path": str(baked),
        }.get
        with (
            patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests({})),
            patch("execution.direct.subprocess.Popen") as launch,
        ):
            _confirm_runner_completion(launch, {"baked_script": reported.as_posix()})

            # When the artist requests a baked copy.
            result = node._save_baked_copy(MagicMock(), MagicMock())

        # Then only a confirmed nonempty file at the requested path counts.
        assert result.success == (state == "saved"), result.details
        assert not result.altered_workflow_state
        assert expected_message in result.details
        assert baked.name in result.details
        if state == "wrong-path":
            assert baked.read_bytes() == script_copy.read_bytes()

    def test_bake_verifies_the_trimmed_destination(
        self, script_copy: Path, nuke_executable: Path, baked_fixture: Path
    ) -> None:
        node = _make_node()
        node.get_parameter_value.side_effect = {
            "script_path": str(script_copy),
            "nuke_executable": str(nuke_executable),
            "baked_script_path": f"  {baked_fixture} \t",
        }.get
        with (
            patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests({})),
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
        ):
            provider.return_value.result.return_value = JobResult(
                "bake", JobStatus.SUCCEEDED, 0, outputs={"baked_script": baked_fixture.as_posix()}
            )

            result = node._save_baked_copy(MagicMock(), MagicMock())

        assert result.success, result.details
        assert result.details == f"Baked copy saved to:\n{baked_fixture}"
        manifest = provider.return_value.submit.call_args.args[0]
        assert manifest.bake_output_path == baked_fixture.as_posix()

    def test_bake_rejects_a_whitespace_only_destination(self, script_copy: Path, nuke_executable: Path) -> None:
        node = _make_node()
        node.get_parameter_value.side_effect = {
            "script_path": str(script_copy),
            "nuke_executable": str(nuke_executable),
            "baked_script_path": " \t",
        }.get
        with (
            patch.object(GriptapeNodes, "handle_request", side_effect=answer_config_requests({})),
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider,
        ):
            result = node._save_baked_copy(MagicMock(), MagicMock())

        assert not result.success
        assert result.details == "Set 'Baked Script Output Path' first."
        provider.assert_not_called()

    def test_unreadable_sidecar_blocks_bake_with_repair_instructions(self, render_node: Any, script_copy: Path) -> None:
        script_copy.with_suffix(".gt.json").write_text("{", encoding="utf-8")
        with patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as provider:
            result = render_node._save_baked_copy(MagicMock(), MagicMock())

        provider.assert_not_called()
        assert not result.success
        assert "Open in Nuke" in result.details

    @pytest.fixture
    def baked_fixture(self, tmp_path: Path) -> Path:
        baked = tmp_path / "baked.nk"
        shutil.copyfile(FIXTURES / "constant_write.nk", baked)
        return baked

    def test_sequence_input_carries_its_range_into_the_bake_manifest(
        self, tmp_path: Path, nuke_executable: Path, baked_fixture: Path
    ) -> None:
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        annotations = [GriptapeAnnotation(node_name="ReadPlate", role="input", gt_name="plate", gt_type="Sequence")]
        sequence = _make_sequence("bg.####.exr", 4, first=1001, last=1048, directory="/plates")

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": str(nuke_executable),
                "baked_script_path": str(baked_fixture),
                "plate": sequence,
            }.get(name)
        )

        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), annotations)
        node._refresh_dynamic_ports(str(nk_file))
        fake_result = JobResult(
            handle="handle-bake",
            status=JobStatus.SUCCEEDED,
            return_code=0,
            outputs={"baked_script": baked_fixture.as_posix()},
        )

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.GriptapeNodes"),
        ):
            instance = MockProvider.return_value
            instance.submit.return_value = "handle-bake"
            instance.result.return_value = fake_result

            result = node._save_baked_copy(MagicMock(), MagicMock())

        assert result.success
        plate = instance.submit.call_args.args[0].inputs["plate"]
        assert plate.path == "/plates/bg.####.exr"
        assert (plate.first, plate.last) == (1001, 1048)

    def test_sequence_output_path_is_sent_in_the_bake_manifest(
        self, tmp_path: Path, nuke_executable: Path, baked_fixture: Path
    ) -> None:
        """A baked copy must point its Write nodes where a render would have written."""
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        annotations = [GriptapeAnnotation(node_name="WriteOut", role="output", gt_name="frames", gt_type="Sequence")]
        node._resolve_sequence_output_path = MagicMock(return_value="/out/nuke/frames/frame_####.png")

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": str(nuke_executable),
                "baked_script_path": str(baked_fixture),
            }.get(name)
        )

        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), annotations)
        node._refresh_dynamic_ports(str(nk_file))
        fake_result = JobResult(
            handle="h", status=JobStatus.SUCCEEDED, return_code=0, outputs={"baked_script": baked_fixture.as_posix()}
        )

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.GriptapeNodes"),
        ):
            instance = MockProvider.return_value
            instance.submit.return_value = "h"
            instance.result.return_value = fake_result

            result = node._save_baked_copy(MagicMock(), MagicMock())

        assert result.success
        frames = instance.submit.call_args.args[0].outputs["frames"]
        assert frames.path == "/out/nuke/frames/frame_####.png"
        assert frames.node == "WriteOut"
        assert frames.type == "Sequence"

    def test_single_image_output_is_sent_in_the_bake_manifest(
        self, tmp_path: Path, nuke_executable: Path, baked_fixture: Path
    ) -> None:
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        annotations = [
            GriptapeAnnotation(node_name="WriteOut", role="output", gt_name="beauty", gt_type="ImageArtifact")
        ]

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": str(nuke_executable),
                "baked_script_path": str(baked_fixture),
            }.get(name)
        )

        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), annotations)
        node._refresh_dynamic_ports(str(nk_file))
        mock_dest_cls = _mock_artifact_to_path_dest("/out/beauty.png")

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
            patch("nuke_nodes.nuke_script_node.GriptapeNodes"),
        ):
            instance = MockProvider.return_value
            instance.submit.return_value = "h"
            instance.result.return_value = JobResult(
                handle="h",
                status=JobStatus.SUCCEEDED,
                return_code=0,
                outputs={"baked_script": baked_fixture.as_posix()},
            )

            result = node._save_baked_copy(MagicMock(), MagicMock())

        assert result.success
        beauty = instance.submit.call_args.args[0].outputs["beauty"]
        assert beauty.path == "/out/beauty.png"
        assert beauty.type == "ImageArtifact"

    def test_bake_does_not_create_placeholder_output_files(
        self, tmp_path: Path, nuke_executable: Path, baked_fixture: Path
    ) -> None:
        """process() pre-creates placeholders for the runner; a bake renders nothing."""
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        annotations = [
            GriptapeAnnotation(node_name="WriteOut", role="output", gt_name="beauty", gt_type="ImageArtifact")
        ]
        node._write_scratch_file = MagicMock()

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": str(nuke_executable),
                "baked_script_path": str(baked_fixture),
            }.get(name)
        )

        write_sidecar(str(nk_file.with_suffix(".gt.json")), str(nk_file), annotations)
        node._refresh_dynamic_ports(str(nk_file))
        mock_dest_cls = _mock_artifact_to_path_dest("/out/beauty.png")

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
            patch("nuke_nodes.nuke_script_node.GriptapeNodes"),
        ):
            instance = MockProvider.return_value
            instance.submit.return_value = "h"
            instance.result.return_value = JobResult(
                handle="h",
                status=JobStatus.SUCCEEDED,
                return_code=0,
                outputs={"baked_script": baked_fixture.as_posix()},
            )

            result = node._save_baked_copy(MagicMock(), MagicMock())

        assert result.success
        node._write_scratch_file.assert_not_called()


class TestScriptPathMacroResolution:
    """Issue #153: a Script Path carrying a project macro must resolve, not be used literally."""

    @pytest.fixture(autouse=True)
    def _no_nuke_config(self) -> Iterator[None]:
        with patch("nuke_nodes.nuke_script_node.GriptapeNodes") as engine:
            engine.handle_request.side_effect = answer_config_requests({})
            yield

    @pytest.fixture(autouse=True)
    def _no_flow_variables(self):  # noqa: ANN202
        # contains_variable_macro matches "{workspace_dir}" too, so without this every test
        # here would reach VariableResolver's own real-engine lazy import, not the
        # nuke_nodes.script_path.GriptapeNodes fake these tests patch.
        with patch("nuke_nodes.nuke_script_node.VariableResolver.get_variables_without_memoizing", return_value=None):
            yield

    @staticmethod
    def _fake_engine(resolved: str):  # noqa: ANN205
        from griptape_nodes.retained_mode.events.project_events import GetPathForMacroResultSuccess

        engine = MagicMock()
        # absolute_path diverges: the engine anchors it on the workspace, and a fake that
        # returns the same string for both cannot catch code reading the wrong field.
        engine.handle_request.return_value = GetPathForMacroResultSuccess(
            resolved_path=Path(resolved),
            absolute_path=Path(f"/engine/workspace{resolved}"),
            result_details="resolved",
        )
        return engine

    def test_open_in_nuke_accepts_a_macro_script_path(self, tmp_path: Path) -> None:
        nk_file = tmp_path / "comp.nk"
        nk_file.write_text("")

        node = _make_node()
        node.get_parameter_value.side_effect = {"script_path": "{workspace_dir}/comp.nk"}.get

        with patch("nuke_nodes.script_path.GriptapeNodes", self._fake_engine(str(nk_file))):
            result = node._open_in_nuke(MagicMock(), MagicMock())

        assert "Nuke executable is not configured for this direct launch" in result.details

    def test_validate_reports_the_resolved_path_not_the_template(self, tmp_path: Path) -> None:
        node = _make_node()
        node.get_parameter_value.side_effect = {"script_path": "{workspace_dir}/missing.nk"}.get

        missing = tmp_path / "missing.nk"
        with patch("nuke_nodes.script_path.GriptapeNodes", self._fake_engine(str(missing))):
            errors = node.validate_before_node_run() or []

        not_found = [e for e in errors if isinstance(e, FileNotFoundError)]
        assert len(not_found) == 1
        assert "{workspace_dir}" not in str(not_found[0])
        assert missing.as_posix() in str(not_found[0])

    def test_open_in_nuke_names_the_resolved_path_when_the_script_is_missing(self, tmp_path: Path) -> None:
        missing = tmp_path / "gone.nk"

        node = _make_node()
        node.get_parameter_value = MagicMock(return_value="{workspace_dir}/gone.nk")

        with patch("nuke_nodes.script_path.GriptapeNodes", self._fake_engine(str(missing))):
            result = node._open_in_nuke(MagicMock(), MagicMock())

        assert missing.as_posix() in result.details
        assert "{workspace_dir}" not in result.details

    def test_save_baked_copy_names_the_resolved_path_when_the_script_is_missing(self, tmp_path: Path) -> None:
        missing = tmp_path / "gone.nk"

        node = _make_node()
        node.get_parameter_value = MagicMock(return_value="{workspace_dir}/gone.nk")

        with patch("nuke_nodes.script_path.GriptapeNodes", self._fake_engine(str(missing))):
            result = node._save_baked_copy(MagicMock(), MagicMock())

        assert missing.as_posix() in result.details
        assert "{workspace_dir}" not in result.details

    def test_after_value_set_refreshes_ports_with_the_resolved_path(self, tmp_path: Path) -> None:
        nk_file = tmp_path / "comp.nk"
        nk_file.write_text("")

        node = _make_node()
        node._refresh_dynamic_ports = MagicMock()
        mock_param = MagicMock()
        mock_param.name = "script_path"

        with patch("nuke_nodes.script_path.GriptapeNodes", self._fake_engine(str(nk_file))):
            node.after_value_set(mock_param, "{workspace_dir}/comp.nk")

        node._refresh_dynamic_ports.assert_called_once_with(nk_file.as_posix())

    def test_validate_resolves_a_flow_variable_that_aprocess_would_have_substituted(self, tmp_path: Path) -> None:
        nk_file = tmp_path / "sh010" / "comp.nk"
        nk_file.parent.mkdir()
        nk_file.write_text("")

        node = _make_node()
        node.get_parameter_value.side_effect = {"script_path": "{workspace_dir}/{shot}/comp.nk"}.get

        with (
            patch("nuke_nodes.script_path.GriptapeNodes", self._fake_engine(f"{tmp_path}/{{shot}}")),
            patch(
                "nuke_nodes.nuke_script_node.VariableResolver.get_variables_without_memoizing",
                return_value={"shot": "sh010"},
            ),
        ):
            errors = node.validate_before_node_run() or []

        unknown_variable_errors = [e for e in errors if "unknown variable" in str(e)]
        assert unknown_variable_errors == []

    def test_validate_reports_unknown_when_no_flow_variable_resolves_shot(self, tmp_path: Path) -> None:
        from griptape_nodes.retained_mode.events.project_events import (
            GetPathForMacroResultFailure,
            PathResolutionFailureReason,
        )

        node = _make_node()
        node.get_parameter_value.side_effect = {"script_path": "{shot}/comp.nk"}.get

        engine = MagicMock()
        engine.handle_request.return_value = GetPathForMacroResultFailure(
            failure_reason=PathResolutionFailureReason.MISSING_REQUIRED_VARIABLES,
            missing_variables={"shot"},
            result_details="missing required variables",
        )

        with (
            patch("nuke_nodes.script_path.GriptapeNodes", engine),
            patch(
                "nuke_nodes.nuke_script_node.VariableResolver.get_variables_without_memoizing",
                return_value=None,
            ),
        ):
            errors = node.validate_before_node_run() or []

        unknown_variable_errors = [e for e in errors if "unknown variable(s) shot" in str(e)]
        assert len(unknown_variable_errors) == 1
