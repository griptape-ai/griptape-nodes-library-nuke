"""Unit tests for NukeScriptNode — pure logic only, no Nuke process spawned."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from griptape_nodes.common.sequences.models import MissingItemPolicy, Sequence
from griptape_nodes.retained_mode.events.config_events import (
    GetConfigValueRequest,
    GetConfigValueResultFailure,
    GetConfigValueResultSuccess,
)
from griptape_nodes.retained_mode.events.os_events import (
    DeleteFileRequest,
    WriteFileRequest,
    WriteFileResultFailure,
    WriteFileResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import GetPathForMacroResultSuccess
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

from nuke_nodes.nuke_script_node import (
    SequencePathAndRange,
    _coerce_knob_value,
    _get_config_value,
    _path_to_artifact,
    _sequence_to_path_and_range,
    _warn_if_outside_render_range,
)

FIXTURES = Path(__file__).parent / "fixtures"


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


def _make_node() -> Any:
    """Instantiate NukeScriptNode with the Griptape framework base mocked out."""
    with patch("nuke_nodes.nuke_script_node.SuccessFailureNode.__init__", return_value=None):
        from nuke_nodes.nuke_script_node import NukeScriptNode

        # Create a per-call subclass so the `parameters` property (which requires
        # root_ui_element from a fully-initialised base) can be safely stubbed.
        _Stub = type("_NukeScriptNodeStub", (NukeScriptNode,), {"parameters": property(lambda self: [])})
        node = _Stub.__new__(_Stub)
        # Replicate what __init__ sets on the instance
        node._dynamic_param_names = []
        node._dynamic_group_names = []
        node._annotations = []
        node._expose_knobs = []
        node._parsed_nodes = []
        node.metadata = {}
        node.parameter_output_values = MagicMock()  # type: ignore[assignment]
        node.name = "NukeScriptNode1"
        node._engine = MagicMock()

        # Stub framework methods used by our code
        node.add_parameter = MagicMock()
        node.add_node_element = MagicMock()
        node.remove_parameter_element_by_name = MagicMock()
        node.get_parameter_value = MagicMock(return_value=None)
        node._clear_execution_status = MagicMock()
        node._set_status_results = MagicMock()
        node._handle_failure_exception = MagicMock()
        node._create_status_parameters = MagicMock()

        return node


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
        with patch("nuke_nodes.nuke_script_node.read_sidecar", return_value=([ann], [], False)):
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
        with patch("nuke_nodes.nuke_script_node.read_sidecar", return_value=([ann], [], False)):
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
        with patch("nuke_nodes.nuke_script_node.read_sidecar", return_value=([ann], [], False)):
            node._refresh_dynamic_ports(str(nk_file))

        created = {c.args[0].name: c.args[0] for c in node.add_parameter.call_args_list}
        assert "src" in created
        assert "Sequence" in created["src"].input_types


class TestEnsureAnnotations:
    def test_noop_when_annotations_already_loaded(self) -> None:
        from script_parser.annotation import GriptapeAnnotation

        node = _make_node()
        node._annotations = [
            GriptapeAnnotation(node_name="Read1", role="input", gt_name="src", gt_type="ImageArtifact")
        ]
        node.get_parameter_value = MagicMock(return_value="/some/path.nk")
        node._ensure_annotations()
        # get_parameter_value should not be called because we returned early
        node.get_parameter_value.assert_not_called()

    def test_noop_when_no_script_path(self) -> None:
        node = _make_node()
        node.get_parameter_value = MagicMock(return_value=None)
        node._ensure_annotations()
        assert node._annotations == []


class TestInitMetadataGroupPreCreation:
    def test_pre_creates_groups_from_metadata(self) -> None:
        from nuke_nodes.nuke_script_node import NukeScriptNode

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

        # Sidecar file must exist for the os.path.exists guard to pass.
        sidecar_file = tmp_path / "grade.gt.json"
        sidecar_file.write_text("{}")

        # read_sidecar returns (annotations, expose_knobs, is_stale).
        with patch("nuke_nodes.nuke_script_node.read_sidecar", return_value=([], [ek], False)):
            node._refresh_dynamic_ports(str(nk_file))

        # Capture the Parameter passed to add_parameter for Grade1_multiply
        created_params = {call.args[0].name: call.args[0] for call in node.add_parameter.call_args_list}
        assert "Grade1_multiply" in created_params
        param = created_params["Grade1_multiply"]
        from griptape_nodes.exe_types.core_types import Trait

        traits = param.find_elements_by_type(Trait)
        assert any(isinstance(t, Slider) for t in traits), "float param should have Slider trait"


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
    @staticmethod
    def _answer(settings: dict[str, Any]) -> Any:
        def handle_request(request: Any) -> Any:
            assert isinstance(request, GetConfigValueRequest)
            if request.category_and_key not in settings:
                return MagicMock(spec=GetConfigValueResultFailure)
            result = MagicMock(spec=GetConfigValueResultSuccess)
            result.value = settings[request.category_and_key]
            return result

        return handle_request

    def test_settings_are_read_with_requests_not_config_manager(self) -> None:
        """A worker refuses ConfigManager while a node runs, so settings must come through a request."""
        node = _make_node()
        settings = {"nuke.executable": "/opt/nuke/Nuke16", "nuke.env": {"OCIO": "/cfg.ocio"}}
        with (
            patch.object(GriptapeNodes, "ConfigManager", side_effect=AssertionError("ConfigManager used")),
            patch.object(GriptapeNodes, "handle_request", side_effect=self._answer(settings)),
        ):
            assert node._resolve_nuke_exe() == "/opt/nuke/Nuke16"
            assert node._build_env(None)["OCIO"] == "/cfg.ocio"

    def test_unset_setting_reads_as_none(self) -> None:
        with patch.object(GriptapeNodes, "handle_request", side_effect=self._answer({})):
            assert _get_config_value("nuke.nuke_path") is None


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
        self, tmp_path: Path, frame_start: int | str | None, frame_end: int | str | None, expected_range: list[int]
    ) -> None:
        from execution.provider import JobResult, JobStatus

        nk_file = tmp_path / "test.nk"
        nk_file.touch()
        node = _make_node()
        node.get_parameter_value = MagicMock(
            side_effect={
                "script_path": str(nk_file),
                "nuke_executable": "/usr/bin/nuke",
                "frame_start": frame_start,
                "frame_end": frame_end,
            }.get
        )

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as mock_provider,
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as mock_griptape,
        ):
            mock_griptape.ConfigManager.return_value.get_config_value.return_value = None
            provider = mock_provider.return_value
            provider.submit.return_value = "handle-123"
            provider.result.return_value = JobResult(
                handle="handle-123", status=JobStatus.SUCCEEDED, return_code=0, log=[], outputs={}
            )

            node.process()

        provider.submit.assert_called_once()
        manifest = provider.submit.call_args.args[0]
        assert manifest.frame_range == expected_range

    def test_sets_success_status_on_zero_return_code(self, tmp_path: Path) -> None:
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        node._annotations = [
            GriptapeAnnotation(node_name="Write1", role="output", gt_name="result", gt_type="ImageArtifact")
        ]
        node._expose_knobs = []

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": "/usr/bin/nuke",
                "frame_start": 1001,
                "frame_end": 1001,
            }.get(name)
        )

        out_file = tmp_path / "out.png"
        out_file.write_bytes(b"")
        fake_result = JobResult(
            handle="handle-123",
            status=JobStatus.SUCCEEDED,
            return_code=0,
            log=[],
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
            write_result.final_file_path = "/fake/temp/placeholder.png"
            MockGT.handle_request.return_value = write_result
            instance = MockProvider.return_value
            instance.submit.return_value = "handle-123"
            instance.result.return_value = fake_result

            node.process()

        node._set_status_results.assert_called_once_with(was_successful=True, result_details="Render complete.")
        node._handle_failure_exception.assert_not_called()

    def test_routes_to_failure_on_nonzero_return_code(self, tmp_path: Path) -> None:
        from execution.provider import JobResult, JobStatus

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        node._annotations = []
        node._expose_knobs = []

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": "/usr/bin/nuke",
                "frame_start": 1001,
                "frame_end": 1001,
            }.get(name)
        )

        fake_result = JobResult(
            handle="handle-456",
            status=JobStatus.FAILED,
            return_code=1,
            log=["Error: missing licence"],
            outputs={},
        )

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as MockGT,
        ):
            MockGT.handle_request.return_value = MagicMock(spec=WriteFileResultSuccess)
            instance = MockProvider.return_value
            instance.submit.return_value = "handle-456"
            instance.result.return_value = fake_result

            node.process()

        call_kwargs = node._set_status_results.call_args.kwargs
        assert call_kwargs["was_successful"] is False
        assert "1" in call_kwargs["result_details"]
        node._handle_failure_exception.assert_called_once()

    def test_sequence_output_produces_sequence_object(self, tmp_path: Path) -> None:
        try:
            from griptape_nodes.common.sequences import MissingItemPolicy  # type: ignore  # noqa: PLC0415, I001
            from griptape_nodes.common.sequences import Sequence as GtSequence  # type: ignore  # noqa: PLC0415, I001
            from griptape_nodes.retained_mode.events.os_events import ScanSequencesResultSuccess  # type: ignore  # noqa: PLC0415, I001
        except (ImportError, AttributeError):
            pytest.skip("Sequence API not available in this engine version")

        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        node._annotations = [
            GriptapeAnnotation(node_name="Write1", role="output", gt_name="frames", gt_type="Sequence")
        ]
        node._expose_knobs = []

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": "/usr/bin/nuke",
                "frame_start": 1001,
                "frame_end": 1002,
            }.get(name)
        )

        seq_path = (tmp_path / "NukeScriptNode1" / "frames_v001" / "frame_####.png").as_posix()
        node._resolve_sequence_output_path = MagicMock(return_value=seq_path)

        fake_result = JobResult(
            handle="handle-seq",
            status=JobStatus.SUCCEEDED,
            return_code=0,
            log=[],
            outputs={"frames": seq_path},
        )

        fake_sequence = GtSequence(
            entries=[],
            first=1001,
            last=1002,
            discovered_first=1001,
            discovered_last=1002,
            padding=4,
            pattern="frame_####.png",
            directory=str(tmp_path),
            policy=MissingItemPolicy.SPLIT,
            present_numbers={1001, 1002},
        )
        scan_success = MagicMock(spec=ScanSequencesResultSuccess)
        scan_success.sequences = [fake_sequence]

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as MockGT,
        ):
            MockGT.handle_request.return_value = scan_success
            instance = MockProvider.return_value
            instance.submit.return_value = "handle-seq"
            instance.result.return_value = fake_result

            node.process()

        from griptape_nodes.retained_mode.events.os_events import MakeDirectoryRequest

        mkdir_calls = [c for c in MockGT.handle_request.call_args_list if isinstance(c.args[0], MakeDirectoryRequest)]
        assert len(mkdir_calls) == 1

        output_val = node.parameter_output_values.__setitem__.call_args[0][1]
        assert isinstance(output_val, GtSequence)
        assert output_val.pattern == "frame_####.png"

    def test_applies_zero_float_knob_override(self, tmp_path: Path) -> None:
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import ExposedKnob

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        node._annotations = []
        ek = ExposedKnob(
            source_node="Grade1",
            knob_ref="Grade1.multiply",
            target_node="Grade1",
            target_knob="multiply",
            param_name="Grade1_multiply",
            knob_type="AColor_Knob",
        )
        node._expose_knobs = [ek]

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": "/usr/bin/nuke",
                "frame_start": 1001,
                "frame_end": 1001,
                "Grade1_multiply": 0.0,
            }.get(name)
        )

        fake_result = JobResult(
            handle="handle-789",
            status=JobStatus.SUCCEEDED,
            return_code=0,
            log=[],
            outputs={},
        )

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.GriptapeNodes") as MockGT,
        ):
            MockGT.handle_request.return_value = MagicMock(spec=WriteFileResultSuccess)
            instance = MockProvider.return_value
            instance.submit.return_value = "handle-789"
            instance.result.return_value = fake_result

            node.process()

        manifest = instance.submit.call_args.args[0]
        assert len(manifest.knob_overrides) == 1
        assert manifest.knob_overrides[0].node == "Grade1"
        assert manifest.knob_overrides[0].knob == "multiply"
        assert manifest.knob_overrides[0].value == pytest.approx(0.0)

    def test_mid_loop_failure_still_cleans_up_earlier_files(self, tmp_path: Path) -> None:
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        node._annotations = [
            GriptapeAnnotation(node_name="Write1", role="output", gt_name="out1", gt_type="ImageArtifact"),
            GriptapeAnnotation(node_name="Write2", role="output", gt_name="out2", gt_type="ImageArtifact"),
        ]
        node._expose_knobs = []
        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": "/usr/bin/nuke",
                "frame_start": 1001,
                "frame_end": 1001,
            }.get(name)
        )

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

        def handle_request_side_effect(request: object) -> object:
            if isinstance(request, WriteFileRequest):
                call_count["n"] += 1
                return write_success if call_count["n"] == 1 else write_failure
            return MagicMock(spec=WriteFileResultSuccess)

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


class TestSaveBakedCopy:
    def test_sequence_input_carries_its_range_into_the_bake_manifest(self, tmp_path: Path) -> None:
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        node._ensure_annotations = MagicMock()
        node._annotations = [
            GriptapeAnnotation(node_name="ReadPlate", role="input", gt_name="plate", gt_type="Sequence")
        ]
        node._expose_knobs = []
        sequence = _make_sequence("bg.####.exr", 4, first=1001, last=1048, directory="/plates")

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": "/usr/bin/nuke",
                "baked_script_path": str(tmp_path / "baked.nk"),
                "plate": sequence,
            }.get(name)
        )

        fake_result = JobResult(handle="handle-bake", status=JobStatus.SUCCEEDED, return_code=0, log=[], outputs={})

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

    def test_sequence_output_path_is_sent_in_the_bake_manifest(self, tmp_path: Path) -> None:
        """A baked copy must point its Write nodes where a render would have written."""
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        node._ensure_annotations = MagicMock()
        node._annotations = [
            GriptapeAnnotation(node_name="WriteOut", role="output", gt_name="frames", gt_type="Sequence")
        ]
        node._expose_knobs = []
        node._resolve_sequence_output_path = MagicMock(return_value="/out/nuke/frames/frame_####.png")

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": "/usr/bin/nuke",
                "baked_script_path": str(tmp_path / "baked.nk"),
            }.get(name)
        )

        fake_result = JobResult(handle="h", status=JobStatus.SUCCEEDED, return_code=0, log=[], outputs={})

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

    def test_single_image_output_is_sent_in_the_bake_manifest(self, tmp_path: Path) -> None:
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        node._ensure_annotations = MagicMock()
        node._annotations = [
            GriptapeAnnotation(node_name="WriteOut", role="output", gt_name="beauty", gt_type="ImageArtifact")
        ]
        node._expose_knobs = []

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": "/usr/bin/nuke",
                "baked_script_path": str(tmp_path / "baked.nk"),
            }.get(name)
        )

        fake_result = JobResult(handle="h", status=JobStatus.SUCCEEDED, return_code=0, log=[], outputs={})
        mock_dest_cls = _mock_artifact_to_path_dest("/out/beauty.png")

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
            patch("nuke_nodes.nuke_script_node.GriptapeNodes"),
        ):
            instance = MockProvider.return_value
            instance.submit.return_value = "h"
            instance.result.return_value = fake_result

            result = node._save_baked_copy(MagicMock(), MagicMock())

        assert result.success
        beauty = instance.submit.call_args.args[0].outputs["beauty"]
        assert beauty.path == "/out/beauty.png"
        assert beauty.type == "ImageArtifact"

    def test_bake_does_not_create_placeholder_output_files(self, tmp_path: Path) -> None:
        """process() pre-creates placeholders for the runner; a bake renders nothing."""
        from execution.provider import JobResult, JobStatus
        from script_parser.annotation import GriptapeAnnotation

        nk_file = tmp_path / "test.nk"
        nk_file.write_text("")

        node = _make_node()
        node._ensure_annotations = MagicMock()
        node._annotations = [
            GriptapeAnnotation(node_name="WriteOut", role="output", gt_name="beauty", gt_type="ImageArtifact")
        ]
        node._expose_knobs = []
        node._write_scratch_file = MagicMock()

        node.get_parameter_value = MagicMock(
            side_effect=lambda name: {
                "script_path": str(nk_file),
                "nuke_executable": "/usr/bin/nuke",
                "baked_script_path": str(tmp_path / "baked.nk"),
            }.get(name)
        )

        fake_result = JobResult(handle="h", status=JobStatus.SUCCEEDED, return_code=0, log=[], outputs={})
        mock_dest_cls = _mock_artifact_to_path_dest("/out/beauty.png")

        with (
            patch("nuke_nodes.nuke_script_node.DirectSubprocessProvider") as MockProvider,
            patch("nuke_nodes.nuke_script_node.ProjectFileDestination", mock_dest_cls),
            patch("nuke_nodes.nuke_script_node.GriptapeNodes"),
        ):
            instance = MockProvider.return_value
            instance.submit.return_value = "h"
            instance.result.return_value = fake_result

            node._save_baked_copy(MagicMock(), MagicMock())

        node._write_scratch_file.assert_not_called()


class TestScriptPathMacroResolution:
    """Issue #153: a Script Path carrying a project macro must resolve, not be used literally."""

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
        node.get_parameter_value = MagicMock(return_value="{workspace_dir}/comp.nk")
        node._resolve_nuke_exe = MagicMock(return_value=None)

        with patch("nuke_nodes.script_path.GriptapeNodes", self._fake_engine(str(nk_file))):
            result = node._open_in_nuke(MagicMock(), MagicMock())

        # Resolution succeeded, so the failure is now about the missing Nuke exe,
        # not about script_path being unset or absent.
        assert "script_path is not set" not in result.details
        assert "Nuke executable not found" in result.details

    def test_validate_reports_the_resolved_path_not_the_template(self, tmp_path: Path) -> None:
        node = _make_node()
        node.get_parameter_value = MagicMock(return_value="{workspace_dir}/missing.nk")
        node._resolve_nuke_exe = MagicMock(return_value=None)
        node._ensure_annotations = MagicMock()

        missing = tmp_path / "missing.nk"
        with patch("nuke_nodes.script_path.GriptapeNodes", self._fake_engine(str(missing))):
            errors = node.validate_before_node_run() or []

        not_found = [e for e in errors if isinstance(e, FileNotFoundError)]
        assert len(not_found) == 1
        assert "{workspace_dir}" not in str(not_found[0])
        assert str(missing) in str(not_found[0])

    def test_open_in_nuke_names_the_resolved_path_when_the_script_is_missing(self, tmp_path: Path) -> None:
        missing = tmp_path / "gone.nk"

        node = _make_node()
        node.get_parameter_value = MagicMock(return_value="{workspace_dir}/gone.nk")
        node._resolve_nuke_exe = MagicMock(return_value=None)

        with patch("nuke_nodes.script_path.GriptapeNodes", self._fake_engine(str(missing))):
            result = node._open_in_nuke(MagicMock(), MagicMock())

        assert str(missing) in result.details
        assert "{workspace_dir}" not in result.details

    def test_save_baked_copy_names_the_resolved_path_when_the_script_is_missing(self, tmp_path: Path) -> None:
        missing = tmp_path / "gone.nk"

        node = _make_node()
        node.get_parameter_value = MagicMock(return_value="{workspace_dir}/gone.nk")
        node._ensure_annotations = MagicMock()

        with patch("nuke_nodes.script_path.GriptapeNodes", self._fake_engine(str(missing))):
            result = node._save_baked_copy(MagicMock(), MagicMock())

        assert str(missing) in result.details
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

        node._refresh_dynamic_ports.assert_called_once_with(str(nk_file))

    def test_validate_resolves_a_flow_variable_that_aprocess_would_have_substituted(self, tmp_path: Path) -> None:
        nk_file = tmp_path / "sh010" / "comp.nk"
        nk_file.parent.mkdir()
        nk_file.write_text("")

        node = _make_node()
        node.get_parameter_value = MagicMock(return_value="{workspace_dir}/{shot}/comp.nk")
        node._resolve_nuke_exe = MagicMock(return_value=None)
        node._ensure_annotations = MagicMock()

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
        node.get_parameter_value = MagicMock(return_value="{shot}/comp.nk")
        node._resolve_nuke_exe = MagicMock(return_value=None)
        node._ensure_annotations = MagicMock()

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
