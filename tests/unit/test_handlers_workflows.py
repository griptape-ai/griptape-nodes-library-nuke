"""Tests for the workflow discovery verbs."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from griptape_nodes.retained_mode.events.workflow_events import (
    ListAllWorkflowsRequest,
    ListAllWorkflowsResultFailure,
    ListAllWorkflowsResultSuccess,
)

from nuke_host_api import engine, shape
from nuke_host_api.events import (
    NukeDescribeWorkflowRequest,
    NukeDescribeWorkflowResultFailure,
    NukeDescribeWorkflowResultSuccess,
    NukeListWorkflowsRequest,
    NukeListWorkflowsResultFailure,
    NukeListWorkflowsResultSuccess,
)
from nuke_host_api.handlers import handle_describe_workflow, handle_list_workflows
from tests.unit.host_api_fakes import SHAPE, WORKFLOW_TABLE, use_engine


def _registry(table: dict) -> dict[type, object]:
    return {ListAllWorkflowsRequest: ListAllWorkflowsResultSuccess(workflows=table, result_details="ok")}


UNREADABLE_REGISTRY = {ListAllWorkflowsRequest: ListAllWorkflowsResultFailure(result_details="registry unavailable")}


class TestListWorkflows:
    async def test_lists_every_workflow_with_its_runnable_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(shape, "is_runnable", lambda entry: (entry["id"] == "runnable_one", "not on disk"))
        table = {
            "runnable_one": {"id": "runnable_one", "name": "Runnable", "description": "d1"},
            "broken_one": {"id": "broken_one", "name": "Broken", "description": "d2"},
        }
        use_engine(monkeypatch, _registry(table))

        result = await handle_list_workflows(NukeListWorkflowsRequest(runnable_only=False))

        assert isinstance(result, NukeListWorkflowsResultSuccess)
        assert {workflow["id"] for workflow in result.workflows} == {"runnable_one", "broken_one"}

    async def test_runnable_only_filters_out_unrunnable_workflows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(shape, "is_runnable", lambda entry: (entry["id"] == "runnable_one", "not on disk"))
        use_engine(monkeypatch, _registry({"runnable_one": {"id": "runnable_one"}, "broken_one": {"id": "broken_one"}}))

        result = await handle_list_workflows(NukeListWorkflowsRequest(runnable_only=True))

        assert isinstance(result, NukeListWorkflowsResultSuccess)
        assert {workflow["id"] for workflow in result.workflows} == {"runnable_one"}

    async def test_a_registry_read_failure_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        use_engine(monkeypatch, UNREADABLE_REGISTRY)

        result = await handle_list_workflows(NukeListWorkflowsRequest())

        assert isinstance(result, NukeListWorkflowsResultFailure)

    async def test_library_workflows_are_templates_whatever_their_template_flag_says(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(shape, "is_runnable", lambda _entry: (True, ""))
        table = {
            "shipped": {"is_griptape_provided": True, "is_template": True},
            "behind_a_node": {"is_griptape_provided": True, "is_template": False},
            "users_template": {"is_griptape_provided": False, "is_template": True},
            "users_workflow": {},
        }
        use_engine(monkeypatch, _registry(table))

        result = await handle_list_workflows(NukeListWorkflowsRequest())

        assert isinstance(result, NukeListWorkflowsResultSuccess)
        flags = {w["id"]: (w["template"], w["library_provided"]) for w in result.workflows}
        assert flags == {
            "shipped": (True, True),
            "behind_a_node": (True, True),
            "users_template": (True, False),
            "users_workflow": (False, False),
        }

    async def test_templates_only_filters_out_ordinary_workflows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(shape, "is_runnable", lambda _entry: (True, ""))
        table = {"shipped": {"is_griptape_provided": True}, "users_template": {"is_template": True}, "plain": {}}
        use_engine(monkeypatch, _registry(table))

        result = await handle_list_workflows(NukeListWorkflowsRequest(templates_only=True))

        assert isinstance(result, NukeListWorkflowsResultSuccess)
        assert {workflow["id"] for workflow in result.workflows} == {"shipped", "users_template"}

    async def test_internal_workflows_are_never_listed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(shape, "is_runnable", lambda _entry: (True, ""))
        use_engine(monkeypatch, _registry({"canary": {"is_internal": True}, "plain": {}}))

        result = await handle_list_workflows(NukeListWorkflowsRequest(runnable_only=False))

        assert isinstance(result, NukeListWorkflowsResultSuccess)
        assert [workflow["id"] for workflow in result.workflows] == ["plain"]


def _install_libraries(
    monkeypatch: pytest.MonkeyPatch, fake: object, workspace: Path, libraries: dict[str, dict]
) -> None:
    """Stand in for the engine's library registry: name -> library_path, workflows, node_files."""
    infos = {
        name: SimpleNamespace(
            library_path=str(library["library_path"]),
            workflow_node_classes=[SimpleNamespace(workflow_file_path=str(f)) for f in library.get("node_files", [])],
        )
        for name, library in libraries.items()
    }
    datas = {name: SimpleNamespace(workflows=library.get("workflows")) for name, library in libraries.items()}
    registry = SimpleNamespace(
        list_libraries=lambda: list(libraries),
        get_library=lambda name: SimpleNamespace(get_library_data=lambda: datas[name]),
    )
    manager = SimpleNamespace(get_library_info_by_library_name=infos.get)
    monkeypatch.setattr(engine, "LibraryRegistry", registry)
    monkeypatch.setattr(fake, "LibraryManager", lambda: manager, raising=False)
    monkeypatch.setattr(engine.WorkflowRegistry, "get_complete_file_path", lambda file_path: str(workspace / file_path))


class TestListWorkflowsLibraryName:
    @pytest.fixture(autouse=True)
    def _all_runnable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(shape, "is_runnable", lambda _entry: (True, ""))

    async def test_a_workflow_in_a_librarys_workflows_list_names_that_library(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        library_dir = tmp_path / "libs" / "standard"
        table = {
            "shipped": {"is_griptape_provided": True, "file_path": str(library_dir / "workflows" / "shipped.py")},
            "users_template": {"is_template": True, "file_path": "users_template.py"},
        }
        fake = use_engine(monkeypatch, _registry(table))
        _install_libraries(
            monkeypatch,
            fake,
            tmp_path / "workspace",
            {"Standard": {"library_path": library_dir / "library.json", "workflows": ["workflows/shipped.py"]}},
        )

        result = await handle_list_workflows(NukeListWorkflowsRequest())

        assert isinstance(result, NukeListWorkflowsResultSuccess)
        assert {w["id"]: w["library_name"] for w in result.workflows} == {"shipped": "Standard", "users_template": ""}

    async def test_a_workflow_behind_a_librarys_workflow_node_names_that_library(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        node_file = tmp_path / "libs" / "tools" / "nodes" / "behind_a_node.py"
        table = {"behind_a_node": {"is_griptape_provided": True, "file_path": str(node_file)}}
        fake = use_engine(monkeypatch, _registry(table))
        _install_libraries(
            monkeypatch,
            fake,
            tmp_path / "workspace",
            {"Tools": {"library_path": tmp_path / "libs" / "tools" / "library.json", "node_files": [node_file]}},
        )

        result = await handle_list_workflows(NukeListWorkflowsRequest())

        assert isinstance(result, NukeListWorkflowsResultSuccess)
        assert result.workflows[0]["library_name"] == "Tools"

    async def test_a_workspace_relative_path_matches_a_library_reached_through_a_symlink(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "workspace"
        real_library = workspace / "libraries" / "standard"
        (real_library / "workflows").mkdir(parents=True)
        linked_library = tmp_path / "linked"
        linked_library.symlink_to(real_library)
        table = {"shipped": {"is_griptape_provided": True, "file_path": "libraries/standard/workflows/shipped.py"}}
        fake = use_engine(monkeypatch, _registry(table))
        _install_libraries(
            monkeypatch,
            fake,
            workspace,
            {"Standard": {"library_path": linked_library / "library.json", "workflows": ["workflows/shipped.py"]}},
        )

        result = await handle_list_workflows(NukeListWorkflowsRequest())

        assert isinstance(result, NukeListWorkflowsResultSuccess)
        assert result.workflows[0]["library_name"] == "Standard"

    async def test_a_library_workflow_no_registered_library_lists_has_an_empty_library_name(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        table = {"orphan": {"is_griptape_provided": True, "file_path": str(tmp_path / "gone" / "orphan.py")}}
        fake = use_engine(monkeypatch, _registry(table))
        _install_libraries(
            monkeypatch,
            fake,
            tmp_path / "workspace",
            {"Standard": {"library_path": tmp_path / "libs" / "standard" / "library.json", "workflows": None}},
        )

        result = await handle_list_workflows(NukeListWorkflowsRequest())

        assert isinstance(result, NukeListWorkflowsResultSuccess)
        assert result.workflows[0]["library_name"] == ""


class TestDescribeWorkflow:
    async def test_describes_inputs_and_outputs_from_the_workflow_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        use_engine(monkeypatch, _registry(WORKFLOW_TABLE))

        result = await handle_describe_workflow(NukeDescribeWorkflowRequest(workflow_id="wf1"))

        assert isinstance(result, NukeDescribeWorkflowResultSuccess)
        assert {declared["parameter"] for declared in result.inputs} == {"topic", "plate"}
        assert {declared["parameter"] for declared in result.outputs} == {"was_successful", "mixed_audio"}

    async def test_parameters_carry_the_authors_default_its_help_text_and_whether_it_may_be_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_engine(monkeypatch, _registry(WORKFLOW_TABLE))

        result = await handle_describe_workflow(NukeDescribeWorkflowRequest(workflow_id="wf1"))

        assert isinstance(result, NukeDescribeWorkflowResultSuccess)
        parameters = {declared["parameter"]: declared for declared in result.inputs}

        assert parameters["topic"]["default_value"] == "a quiet harbour at dusk"
        assert parameters["topic"]["tooltip"] == "What the shot is about."
        assert parameters["topic"]["settable"] is True

        assert parameters["plate"]["default_value"] is None
        assert parameters["plate"]["settable"] is False

    async def test_a_parameter_the_engine_gave_no_metadata_for_still_describes_completely(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Older workflow_shape entries carry only a type, and every field must still be present.

        A host indexes these keys unconditionally, so an absent one is a crash, not a default.
        """
        use_engine(monkeypatch, _registry(WORKFLOW_TABLE))

        result = await handle_describe_workflow(NukeDescribeWorkflowRequest(workflow_id="wf1"))

        assert isinstance(result, NukeDescribeWorkflowResultSuccess)
        bare = next(declared for declared in result.outputs if declared["parameter"] == "was_successful")
        assert bare["default_value"] is None
        assert bare["choices"] == []
        assert bare["tooltip"] == ""
        assert bare["settable"] is True
        assert bare["hidden"] is False
        assert bare["multiline"] is False

    async def test_an_unknown_workflow_id_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        use_engine(monkeypatch, _registry({}))

        result = await handle_describe_workflow(NukeDescribeWorkflowRequest(workflow_id="ghost"))

        assert isinstance(result, NukeDescribeWorkflowResultFailure)
        assert result.workflow_id == "ghost"

    async def test_an_unknown_id_and_an_unreadable_registry_are_different_answers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One is worth a retry and the other never is, so the wording must separate them."""
        use_engine(monkeypatch, _registry({}))
        unknown = await handle_describe_workflow(NukeDescribeWorkflowRequest(workflow_id="ghost"))

        use_engine(monkeypatch, UNREADABLE_REGISTRY)
        unreadable = await handle_describe_workflow(NukeDescribeWorkflowRequest(workflow_id="ghost"))

        assert isinstance(unknown, NukeDescribeWorkflowResultFailure)
        assert isinstance(unreadable, NukeDescribeWorkflowResultFailure)
        assert "no workflow with that name is registered" in str(unknown.result_details)
        assert "could not read the workflow registry" in str(unreadable.result_details)

    async def test_a_registry_read_failure_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        use_engine(monkeypatch, UNREADABLE_REGISTRY)

        result = await handle_describe_workflow(NukeDescribeWorkflowRequest(workflow_id="wf1"))

        assert isinstance(result, NukeDescribeWorkflowResultFailure)


async def test_describe_lists_the_same_parameters_execute_will_accept(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host sets what describe published, so the two must be built from one projection."""
    use_engine(monkeypatch, _registry(WORKFLOW_TABLE))

    result = await handle_describe_workflow(NukeDescribeWorkflowRequest(workflow_id="wf1"))

    assert isinstance(result, NukeDescribeWorkflowResultSuccess)
    described = {(declared["node"], declared["parameter"]) for declared in result.inputs}
    assert described == set(shape.input_parameter_types(SHAPE))
