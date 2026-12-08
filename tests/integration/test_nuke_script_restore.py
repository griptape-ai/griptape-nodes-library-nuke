from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from griptape_nodes.common.sequences.models import Sequence
from griptape_nodes.retained_mode.events.app_events import WorkflowOpenedEvent
from griptape_nodes.retained_mode.events.base_events import AppEvent
from griptape_nodes.retained_mode.events.connection_events import (
    ListConnectionsForNodeRequest,
    ListConnectionsForNodeResultSuccess,
    OutgoingConnection,
)
from griptape_nodes.retained_mode.events.context_events import (
    CloseWorkflowRequest,
    CloseWorkflowResultSuccess,
    OpenWorkflowRequest,
    OpenWorkflowResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import StartFlowRequest, StartFlowResultSuccess
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import (
    SendNodeMessageRequest,
    SendNodeMessageResultFailure,
    SendNodeMessageResultSuccess,
)
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterToNodeRequest,
    AddParameterToNodeResultSuccess,
    SetParameterValueRequest,
    SetParameterValueResultSuccess,
)
from griptape_nodes.retained_mode.events.variable_events import CreateVariableRequest, CreateVariableResultSuccess
from griptape_nodes.retained_mode.events.workflow_events import SaveWorkflowRequest, SaveWorkflowResultSuccess
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

from execution.installations import HeadlessLaunch
from execution.provider import JobResult, JobStatus
from nuke_runner.manifest import JobManifest, KnobOverride
from script_parser.annotation import GriptapeAnnotation
from script_parser.sidecar import write_sidecar

from .fixtures.canary.canary_workflow_builder import connect, create_node

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "unit" / "fixtures"


@pytest.mark.parametrize("use_flow_variable", [False, True])
def test_reopening_a_workflow_with_stale_annotations_warns_and_preserves_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_flow_variable: bool
) -> None:
    monkeypatch.setenv("GTN_CONFIG_ENABLE_WORKSPACE_FILE_WATCHING", "false")
    script = tmp_path / "constant_write.nk"
    shutil.copyfile(FIXTURES / script.name, script)
    shutil.copyfile(FIXTURES / "constant_write.gt.json", script.with_suffix(".gt.json"))
    registered = GriptapeNodes.handle_request(
        RegisterLibraryFromFileRequest(file_path=str(ROOT / "griptape-nodes-library.json"))
    )
    assert isinstance(registered, RegisterLibraryFromFileResultSuccess), registered
    opened = GriptapeNodes.handle_request(OpenWorkflowRequest(display_name="Sidecar restore"))
    assert isinstance(opened, OpenWorkflowResultSuccess), opened
    engine = GriptapeNodes.get_instance()
    events: asyncio.Queue = asyncio.Queue()
    engine.event_manager.initialize_queue(events)
    workflow = engine.open_workflows.find(opened.open_workflow.workflow_id)
    assert workflow is not None
    with engine.bind_workflow(workflow):
        flow = GriptapeNodes.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="Main"))
        assert isinstance(flow, CreateFlowResultSuccess), flow
        create_node("NukeStartFlow", "Start", flow.flow_name)
        create_node("NukeScriptNode", "Render", flow.flow_name)
        create_node("NukeEndFlow", "End", flow.flow_name)
        script_path = script.as_posix()
        if use_flow_variable:
            variable = GriptapeNodes.handle_request(
                CreateVariableRequest(name="comp_path", type="str", value=script_path, owning_flow=flow.flow_name)
            )
            assert isinstance(variable, CreateVariableResultSuccess), variable
            script_path = "{comp_path}"
        script_set = GriptapeNodes.handle_request(
            SetParameterValueRequest(node_name="Render", parameter_name="script_path", value=script_path)
        )
        assert isinstance(script_set, SetParameterValueResultSuccess), script_set
        override_set = GriptapeNodes.handle_request(
            SetParameterValueRequest(node_name="Render", parameter_name="Bg_color", value=0.5)
        )
        assert isinstance(override_set, SetParameterValueResultSuccess), override_set
        added = GriptapeNodes.handle_request(
            AddParameterToNodeRequest(
                node_name="End",
                parameter_name="image",
                default_value=None,
                tooltip="",
                input_types=["ImageArtifact"],
                type="ImageArtifact",
                mode_allowed_output=False,
            )
        )
        assert isinstance(added, AddParameterToNodeResultSuccess), added
        connect("Start", "exec_out", "Render", "exec_in")
        connect("Render", "exec_out", "End", "exec_in")
        connect("Render", "constantoutput", "End", "image")
        node_type = type(engine.node_manager.get_node_by_name_in(workflow, "Render"))
        saved = GriptapeNodes.handle_request(SaveWorkflowRequest(file_name="sidecar_restore"))
        assert isinstance(saved, SaveWorkflowResultSuccess), saved
    closed = GriptapeNodes.handle_request(CloseWorkflowRequest(workflow_id=workflow.workflow_id))
    assert isinstance(closed, CloseWorkflowResultSuccess), closed

    sidecar_path = script.with_suffix(".gt.json")
    contents = json.loads(sidecar_path.read_text(encoding="utf-8"))
    contents["script_hash"] = "sha256:old"
    sidecar_path.write_text(json.dumps(contents), encoding="utf-8")
    with patch.object(node_type, "_refresh_dynamic_ports", side_effect=AssertionError("Restore rebuilt ports")):
        reopened = GriptapeNodes.handle_request(OpenWorkflowRequest(workflow_name=saved.workflow_name))
    assert isinstance(reopened, OpenWorkflowResultSuccess), reopened
    assert not reopened.already_open
    restored = engine.open_workflows.find(reopened.open_workflow.workflow_id)
    assert restored is not None
    opened_event = None
    while not events.empty():
        event = events.get_nowait()
        if (
            isinstance(event, AppEvent)
            and isinstance(event.payload, WorkflowOpenedEvent)
            and event.payload.open_workflow.workflow_id == restored.workflow_id
        ):
            opened_event = event.payload
            break
    assert opened_event is not None
    engine.broadcast_app_event(opened_event)
    node = engine.node_manager.get_node_by_name_in(restored, "Render")
    warning = node.get_message_by_name_or_element_id("annotation_warning")
    assert warning is not None and not warning.hide
    assert "changed since it was annotated" in warning.value
    with engine.bind_workflow(restored):
        connections = GriptapeNodes.handle_request(ListConnectionsForNodeRequest(node_name="Render"))
    assert isinstance(connections, ListConnectionsForNodeResultSuccess), connections
    assert OutgoingConnection("constantoutput", "End", "image") in connections.outgoing_connections

    manifests: list[JobManifest] = []

    class FakeProvider:
        def __init__(self, _launch: HeadlessLaunch, *, env: dict[str, str]) -> None:  # noqa: ARG002
            self.outputs: dict[str, str] = {}

        def submit(self, manifest: JobManifest) -> str:
            manifests.append(manifest)
            if manifest.bake_output_path:
                shutil.copyfile(manifest.script, manifest.bake_output_path)
                self.outputs = {"baked_script": manifest.bake_output_path}
            else:
                path = manifest.outputs["constantoutput"].path
                Path(path).write_bytes(b"rendered image")
                self.outputs = {"constantoutput": path}
            return "render"

        def result(self, handle: str) -> JobResult:
            return JobResult(handle, JobStatus.SUCCEEDED, 0, outputs=self.outputs)

    with (
        engine.bind_workflow(restored),
        patch.dict(node_type.process.__globals__, {"DirectSubprocessProvider": FakeProvider}),
    ):
        executable_set = GriptapeNodes.handle_request(
            SetParameterValueRequest(node_name="Render", parameter_name="nuke_executable", value=str(script))
        )
        assert isinstance(executable_set, SetParameterValueResultSuccess), executable_set
        rendered = GriptapeNodes.handle_request(StartFlowRequest(flow_name="Main"))
        assert isinstance(rendered, StartFlowResultSuccess), rendered
        end = engine.node_manager.get_node_by_name_in(restored, "End")
        assert end.get_parameter_value("image") == node.parameter_output_values["constantoutput"]
        baked_path = (tmp_path / "baked.nk").as_posix()
        bake_path_set = GriptapeNodes.handle_request(
            SetParameterValueRequest(node_name="Render", parameter_name="baked_script_path", value=baked_path)
        )
        assert isinstance(bake_path_set, SetParameterValueResultSuccess), bake_path_set
        baked = node._save_baked_copy(MagicMock(), MagicMock())  # type: ignore[attr-defined]
        assert baked.success, baked
    assert manifests[-1].bake_output_path == baked_path
    assert manifests[-1].knob_overrides == [KnobOverride(node="Bg", knob="color", value=0.5)]


def test_refresh_preserves_ports_and_connections_until_sidecar_names_are_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a node with a connected output and a saved knob value.
    monkeypatch.setenv("GTN_CONFIG_ENABLE_WORKSPACE_FILE_WATCHING", "false")
    script = tmp_path / "constant_write.nk"
    sidecar = script.with_suffix(".gt.json")
    shutil.copyfile(FIXTURES / script.name, script)
    shutil.copyfile(FIXTURES / sidecar.name, sidecar)
    registered = GriptapeNodes.handle_request(
        RegisterLibraryFromFileRequest(file_path=str(ROOT / "griptape-nodes-library.json"))
    )
    assert isinstance(registered, RegisterLibraryFromFileResultSuccess), registered
    opened = GriptapeNodes.handle_request(OpenWorkflowRequest(display_name="Sidecar refresh"))
    assert isinstance(opened, OpenWorkflowResultSuccess), opened
    engine = GriptapeNodes.get_instance()
    workflow = engine.open_workflows.find(opened.open_workflow.workflow_id)
    assert workflow is not None
    with engine.bind_workflow(workflow):
        flow = GriptapeNodes.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="Main"))
        assert isinstance(flow, CreateFlowResultSuccess), flow
        create_node("NukeScriptNode", "Render", flow.flow_name)
        create_node("NukeEndFlow", "End", flow.flow_name)
        script_set = GriptapeNodes.handle_request(
            SetParameterValueRequest(node_name="Render", parameter_name="script_path", value=script.as_posix())
        )
        assert isinstance(script_set, SetParameterValueResultSuccess), script_set
        override_set = GriptapeNodes.handle_request(
            SetParameterValueRequest(node_name="Render", parameter_name="Bg_color", value=0.5)
        )
        assert isinstance(override_set, SetParameterValueResultSuccess), override_set
        added = GriptapeNodes.handle_request(
            AddParameterToNodeRequest(
                node_name="End",
                parameter_name="image",
                input_types=["ImageArtifact"],
                type="ImageArtifact",
                default_value=None,
                tooltip="",
                mode_allowed_output=False,
            )
        )
        assert isinstance(added, AddParameterToNodeResultSuccess), added
        connect("Render", "constantoutput", "End", "image")
        node = engine.node_manager.get_node_by_name_in(workflow, "Render")
        output = node.get_parameter_by_name("constantoutput")
        group = node.get_group_by_name_or_element_id("Outputs")
        control = node.get_parameter_by_name("Bg_color")
        assert output is not None and group is not None and control is not None
        group_names = list(node.metadata["_nuke_dynamic_groups"])

        # When Refresh UI reads a sidecar with a name the engine cannot add.
        contents = json.loads(sidecar.read_text(encoding="utf-8"))
        contents["annotations"][0]["gt_name"] = "beauty pass"
        sidecar.write_text(json.dumps(contents), encoding="utf-8")
        rejected = GriptapeNodes.handle_request(
            SendNodeMessageRequest(
                node_name="Render", optional_element_name="refresh_ui", message_type="on_click", message=None
            )
        )

        # Then the live interface and its connection survive.
        assert isinstance(rejected, SendNodeMessageResultFailure), rejected
        assert "beauty pass" in str(rejected.result_details)
        assert node.get_parameter_by_name("constantoutput") is output
        assert node.get_group_by_name_or_element_id("Outputs") is group
        assert node.get_parameter_by_name("Bg_color") is control
        assert node.get_parameter_value("Bg_color") == 0.5
        assert node.metadata["_nuke_dynamic_groups"] == group_names
        warning = node.get_message_by_name_or_element_id("annotation_warning")
        assert warning is not None and not warning.hide
        assert "beauty pass" in warning.value
        connections = GriptapeNodes.handle_request(ListConnectionsForNodeRequest(node_name="Render"))
        assert isinstance(connections, ListConnectionsForNodeResultSuccess), connections
        assert OutgoingConnection("constantoutput", "End", "image") in connections.outgoing_connections

        contents["annotations"][0]["gt_name"] = "beauty_pass"
        sidecar.write_text(json.dumps(contents), encoding="utf-8")
        refreshed = GriptapeNodes.handle_request(
            SendNodeMessageRequest(
                node_name="Render", optional_element_name="refresh_ui", message_type="on_click", message=None
            )
        )
        assert isinstance(refreshed, SendNodeMessageResultSuccess), refreshed
        assert node.get_parameter_by_name("beauty_pass") is not None
        assert node.get_parameter_by_name("constantoutput") is None
        assert warning.hide and warning.value == ""


@pytest.mark.skipif(not os.environ.get("NUKE_EXECUTABLE"), reason="NUKE_EXECUTABLE not set")
def test_real_sequence_rerender_keeps_destination_and_outside_range_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GTN_CONFIG_ENABLE_WORKSPACE_FILE_WATCHING", "false")
    script = tmp_path / "constant_write.nk"
    shutil.copyfile(FIXTURES / script.name, script)
    write_sidecar(
        str(script.with_suffix(".gt.json")),
        str(script),
        [GriptapeAnnotation("ConstantOutput", "output", "frames", "Sequence")],
    )
    registered = GriptapeNodes.handle_request(
        RegisterLibraryFromFileRequest(file_path=str(ROOT / "griptape-nodes-library.json"))
    )
    assert isinstance(registered, RegisterLibraryFromFileResultSuccess), registered
    opened = GriptapeNodes.handle_request(OpenWorkflowRequest(display_name="Sequence rerender"))
    assert isinstance(opened, OpenWorkflowResultSuccess), opened
    engine = GriptapeNodes.get_instance()
    workflow = engine.open_workflows.find(opened.open_workflow.workflow_id)
    assert workflow is not None
    with engine.bind_workflow(workflow):
        flow = GriptapeNodes.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="Main"))
        assert isinstance(flow, CreateFlowResultSuccess), flow
        create_node("NukeStartFlow", "Start", flow.flow_name)
        create_node("NukeScriptNode", "Render", flow.flow_name)
        create_node("NukeEndFlow", "End", flow.flow_name)
        connect("Start", "exec_out", "Render", "exec_in")
        connect("Render", "exec_out", "End", "exec_in")
        node = engine.node_manager.get_node_by_name_in(workflow, "Render")
        for param, value in {
            "script_path": script.as_posix(),
            "nuke_executable": os.environ["NUKE_EXECUTABLE"],
            "frame_start": 1,
            "frame_end": 2,
        }.items():
            result = GriptapeNodes.handle_request(
                SetParameterValueRequest(node_name="Render", parameter_name=param, value=value)
            )
            assert isinstance(result, SetParameterValueResultSuccess), result
        first = GriptapeNodes.handle_request(StartFlowRequest(flow_name=flow.flow_name))
        assert isinstance(first, StartFlowResultSuccess), first
        sequence = node.parameter_output_values["frames"]
        assert isinstance(sequence, Sequence)
        assert sequence.present_numbers == {1, 2}
        second_frame = Path(sequence.entries[1].path)
        original_bytes = second_frame.read_bytes()
        shortened = GriptapeNodes.handle_request(
            SetParameterValueRequest(node_name="Render", parameter_name="frame_end", value=1)
        )
        assert isinstance(shortened, SetParameterValueResultSuccess), shortened
        rerun = GriptapeNodes.handle_request(StartFlowRequest(flow_name=flow.flow_name))
        assert isinstance(rerun, StartFlowResultSuccess), rerun
        updated = node.parameter_output_values["frames"]
    assert isinstance(updated, Sequence)
    assert updated.present_numbers == {1}
    assert Path(updated.directory) == second_frame.parent
    assert second_frame.read_bytes() == original_bytes
    assert not list(second_frame.parent.parent.glob(f".{second_frame.parent.name}-*"))
