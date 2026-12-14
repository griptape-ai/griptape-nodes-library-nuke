"""Tests for the multi-workflow protocol version, and for version 1 hosts staying as they were.

The negotiated version changes one decision: what a load replaces. Everything else follows from
how many workflows that leaves loaded.
"""

from __future__ import annotations

from typing import Any

import pytest
from griptape_nodes.retained_mode.events.app_events import GetEngineNameRequest, GetEngineVersionRequest
from griptape_nodes.retained_mode.events.context_events import CloseWorkflowRequest
from griptape_nodes.retained_mode.events.execution_events import (
    CancelFlowRequest,
    CancelFlowResultSuccess,
    GetFlowStateRequest,
    GetFlowStateResultSuccess,
    NodeErrorEvent,
    NodeStartProcessEvent,
    StartFlowRequest,
)
from griptape_nodes.retained_mode.events.workflow_events import ListAllWorkflowsRequest, ListAllWorkflowsResultSuccess

from nuke_host_api import execution_bridge, host_claim, loaded_workflow, notify
from nuke_host_api.events import (
    NukeCancelExecutionRequest,
    NukeConnectRequest,
    NukeConnectResultFailure,
    NukeConnectResultSuccess,
    NukeExecuteWorkflowRequest,
    NukeExecuteWorkflowResultFailure,
    NukeExecuteWorkflowResultSuccess,
    NukeGetExecutionStateRequest,
    NukeGetParameterValuesRequest,
    NukeLoadWorkflowRequest,
    NukeLoadWorkflowResultFailure,
    NukeLoadWorkflowResultSuccess,
    NukeNodeStateEvent,
    NukeSetParameterValuesRequest,
)
from nuke_host_api.execution_bridge import ExecutionBridge
from nuke_host_api.handlers import (
    handle_cancel_execution,
    handle_connect,
    handle_execute_workflow,
    handle_get_execution_state,
    handle_get_parameter_values,
    handle_load_workflow,
    handle_set_parameter_values,
)
from nuke_host_api.protocol import MULTI_WORKFLOW_PROTOCOL_VERSION, PROTOCOL_VERSION
from tests.detached_run import settled
from tests.unit.host_api_fakes import (
    ENGINE_NAME,
    ENGINE_VERSION,
    SHAPE,
    EnvelopeWorkflow,
    FakeEngine,
    connect_multi_workflow_host,
    execute_responses,
    load_responses,
    use_engine,
)

TWO_WORKFLOWS = {
    ListAllWorkflowsRequest: ListAllWorkflowsResultSuccess(
        workflows={
            "wf0": {"name": "WF Zero", "description": "", "workflow_shape": SHAPE},
            "wf1": {"name": "WF One", "description": "", "workflow_shape": SHAPE},
        },
        result_details="ok",
    )
}
BUSY_FLOW = GetFlowStateResultSuccess(
    control_nodes=["C1"], resolving_nodes=["N1"], involved_nodes=["N1"], result_details="busy"
)


def _engine(monkeypatch: pytest.MonkeyPatch, overrides: dict[type, Any] | None = None) -> FakeEngine:
    return use_engine(monkeypatch, {**load_responses(), **execute_responses(), **TWO_WORKFLOWS, **(overrides or {})})


async def _load_both() -> None:
    for workflow_id in ("wf0", "wf1"):
        result = await handle_load_workflow(NukeLoadWorkflowRequest(workflow_id=workflow_id))
        assert isinstance(result, NukeLoadWorkflowResultSuccess), result.result_details


def _closes(engine: FakeEngine) -> list[str]:
    return [r.workflow_id for r in engine.requests if isinstance(r, CloseWorkflowRequest)]


class TestNegotiation:
    @pytest.fixture(autouse=True)
    def _no_bridge(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A granted connect installs the event bridge, which these tests are not about."""
        monkeypatch.setattr(execution_bridge, "ensure_installed", lambda: None)

    @pytest.mark.parametrize(
        ("offered", "negotiated"),
        [([], PROTOCOL_VERSION), ([1], 1), ([1, 2], 2), ([2], 2)],
    )
    async def test_the_claim_records_the_version_the_host_negotiated(
        self, monkeypatch: pytest.MonkeyPatch, offered: list[int], negotiated: int
    ) -> None:
        use_engine(monkeypatch, {GetEngineVersionRequest: ENGINE_VERSION, GetEngineNameRequest: ENGINE_NAME})
        EnvelopeWorkflow(monkeypatch)

        result = await handle_connect(NukeConnectRequest(client_protocol_versions=offered, client_name="Nuke shot_040"))

        assert isinstance(result, NukeConnectResultSuccess)
        assert result.protocol_version == negotiated
        assert host_claim.negotiated_version() == negotiated

    async def test_an_engine_that_cannot_name_event_workflows_serves_version_1_to_a_multi_workflow_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Several loaded workflows need to know which one each event is from, so that engine offers version 1 only."""
        use_engine(monkeypatch, {GetEngineVersionRequest: ENGINE_VERSION, GetEngineNameRequest: ENGINE_NAME})

        result = await handle_connect(NukeConnectRequest(client_protocol_versions=[1, 2], client_name="Nuke shot_040"))

        assert isinstance(result, NukeConnectResultSuccess)
        assert (result.protocol_version, result.supported_protocol_versions) == (1, [1])

    async def test_an_engine_that_cannot_name_event_workflows_refuses_a_version_2_only_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_engine(monkeypatch)

        result = await handle_connect(NukeConnectRequest(client_protocol_versions=[2], client_name="Nuke shot_040"))

        assert isinstance(result, NukeConnectResultFailure)
        assert result.supported_protocol_versions == [1]
        assert host_claim.held() is None

    def test_with_no_host_connected_requests_are_handled_as_version_1(self) -> None:
        assert host_claim.negotiated_version() == PROTOCOL_VERSION == 1


class TestVersion1HostSwitchingWorkflows:
    """What a version 1 plugin does to change workflows: load another, then act on it without an id."""

    async def test_the_second_load_replaces_the_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _engine(monkeypatch)

        await _load_both()

        assert _closes(engine) == ["wf0-open"]
        assert [entry.name for entry in loaded_workflow.all_loaded()] == ["wf1"]

    async def test_an_execute_naming_no_workflow_runs_the_one_loaded_last(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = _engine(monkeypatch)
        await _load_both()

        result = await handle_execute_workflow(NukeExecuteWorkflowRequest())
        await settled()

        assert isinstance(result, NukeExecuteWorkflowResultSuccess)
        assert result.workflow_id == "wf1"
        assert engine.named_for(StartFlowRequest) == ["wf1-open"]


class TestMultiWorkflowLoad:
    async def test_loading_a_different_name_adds_it_and_closes_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _engine(monkeypatch)
        connect_multi_workflow_host()

        await _load_both()

        assert _closes(engine) == []
        assert {entry.name for entry in loaded_workflow.all_loaded()} == {"wf0", "wf1"}

    async def test_a_running_workflow_does_not_block_loading_another(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Nothing the host loaded is being replaced, so nothing is checked for a run."""
        engine = _engine(monkeypatch, {GetFlowStateRequest: BUSY_FLOW})
        connect_multi_workflow_host()
        assert isinstance(
            await handle_load_workflow(NukeLoadWorkflowRequest(workflow_id="wf0")), NukeLoadWorkflowResultSuccess
        )

        result = await handle_load_workflow(NukeLoadWorkflowRequest(workflow_id="wf1"))

        assert isinstance(result, NukeLoadWorkflowResultSuccess)
        assert engine.named_for(GetFlowStateRequest) == []

    async def test_reloading_one_name_reopens_only_that_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _engine(monkeypatch)
        connect_multi_workflow_host()
        await _load_both()

        result = await handle_load_workflow(NukeLoadWorkflowRequest(workflow_id="wf0"))

        assert isinstance(result, NukeLoadWorkflowResultSuccess)
        assert _closes(engine) == ["wf0-open"]
        assert {entry.name for entry in loaded_workflow.all_loaded()} == {"wf0", "wf1"}

    async def test_reloading_a_running_workflow_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _engine(monkeypatch, {GetFlowStateRequest: BUSY_FLOW})
        connect_multi_workflow_host()
        await _load_both()

        result = await handle_load_workflow(NukeLoadWorkflowRequest(workflow_id="wf0"))

        assert isinstance(result, NukeLoadWorkflowResultFailure)
        assert _closes(engine) == []


class TestVersion1HostAfterAMultiWorkflowHost:
    """A version 1 host can't send workflow_id, so it is told to load, and a version 1 load replaces them all."""

    async def test_it_is_told_to_load_rather_than_to_name_a_workflow(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _engine(monkeypatch)
        connect_multi_workflow_host()
        await _load_both()
        host_claim.claim("Nuke shot_040", force=True, protocol_version=1)

        result = await handle_get_execution_state(NukeGetExecutionStateRequest())

        assert not result.succeeded()
        assert "NukeLoadWorkflowRequest" in str(result.result_details)
        assert "name one with workflow_id" not in str(result.result_details)

    async def test_its_load_replaces_every_loaded_workflow(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _engine(monkeypatch)
        connect_multi_workflow_host()
        await _load_both()
        host_claim.claim("Nuke shot_040", force=True, protocol_version=1)

        await handle_load_workflow(NukeLoadWorkflowRequest(workflow_id="wf0"))

        assert [entry.name for entry in loaded_workflow.all_loaded()] == ["wf0"]
        assert "wf1-open" in _closes(engine)


class TestOneCopyPerName:
    """A request names a workflow by registry name, which picks out one copy only because a host holds one."""

    async def test_loading_a_template_again_reloads_it_instead_of_opening_a_second_copy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = _engine(monkeypatch)
        connect_multi_workflow_host()
        await _load_both()

        await handle_load_workflow(NukeLoadWorkflowRequest(workflow_id="wf1"))

        assert [entry.name for entry in loaded_workflow.all_loaded()].count("wf1") == 1
        assert _closes(engine) == ["wf1-open"]

    async def test_a_request_cannot_name_a_workflow_by_its_open_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The open id is the engine's, never sent to a host, so matching it could only pick the wrong workflow."""
        engine = _engine(monkeypatch)
        connect_multi_workflow_host()
        await _load_both()

        result = await handle_execute_workflow(NukeExecuteWorkflowRequest(workflow_id="wf1-open"))

        assert isinstance(result, NukeExecuteWorkflowResultFailure)
        assert engine.named_for(StartFlowRequest) == []


class TestMultiWorkflowVerbs:
    @pytest.mark.parametrize(
        ("handler", "request_payload"),
        [
            (handle_execute_workflow, NukeExecuteWorkflowRequest()),
            (handle_get_parameter_values, NukeGetParameterValuesRequest()),
            (handle_set_parameter_values, NukeSetParameterValuesRequest(inputs={"Start Flow": {"topic": "x"}})),
            (handle_get_execution_state, NukeGetExecutionStateRequest()),
            (handle_cancel_execution, NukeCancelExecutionRequest()),
        ],
    )
    async def test_a_verb_naming_no_workflow_is_refused_while_several_are_loaded(
        self, monkeypatch: pytest.MonkeyPatch, handler: Any, request_payload: Any
    ) -> None:
        engine = _engine(monkeypatch)
        connect_multi_workflow_host()
        await _load_both()
        before = len(engine.requests)

        result = await handler(request_payload)

        assert not result.succeeded()
        assert loaded_workflow.ambiguous_reason() in str(result.result_details)
        assert len(engine.requests) == before, "an ambiguous request must not reach the engine"

    async def test_two_loaded_workflows_run_at_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _engine(monkeypatch)
        connect_multi_workflow_host()
        await _load_both()

        first = await handle_execute_workflow(NukeExecuteWorkflowRequest(workflow_id="wf0"))
        second = await handle_execute_workflow(NukeExecuteWorkflowRequest(workflow_id="wf1"))
        again = await handle_execute_workflow(NukeExecuteWorkflowRequest(workflow_id="wf0"))
        await settled()

        assert isinstance(first, NukeExecuteWorkflowResultSuccess)
        assert isinstance(second, NukeExecuteWorkflowResultSuccess)
        assert isinstance(again, NukeExecuteWorkflowResultFailure), "one run at a time per workflow"
        assert set(engine.named_for(StartFlowRequest)) == {"wf0-open", "wf1-open"}

    async def test_cancel_names_the_workflow_it_stops(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _engine(monkeypatch, {CancelFlowRequest: CancelFlowResultSuccess(result_details="ok")})
        connect_multi_workflow_host()
        await _load_both()

        await handle_cancel_execution(NukeCancelExecutionRequest(workflow_id="wf1"))

        assert engine.named_for(CancelFlowRequest) == ["wf1-open"]


class TestNotifications:
    @pytest.fixture
    def published(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
        sent: list[Any] = []
        monkeypatch.setattr(notify, "publish", sent.append)
        return sent

    def _load(self, engine: FakeEngine, *names: str) -> None:
        for name in names:
            engine.open_workflows.open(f"{name}-open")
            loaded_workflow.record(f"{name}-open", name, opened_by_host=True)

    def test_an_event_names_the_workflow_that_emitted_it(
        self, monkeypatch: pytest.MonkeyPatch, published: list[Any]
    ) -> None:
        engine = use_engine(monkeypatch)
        self._load(engine, "wf0", "wf1")

        with engine.bind_workflow(engine.open_workflows.find("wf1-open")):
            ExecutionBridge()._on_node_start(NodeStartProcessEvent(node_name="Blur"))

        assert [(p.node_name, p.workflow_id) for p in published if isinstance(p, NukeNodeStateEvent)] == [
            ("Blur", "wf1")
        ]

    def test_unbound_work_belongs_to_the_lone_loaded_workflow(
        self, monkeypatch: pytest.MonkeyPatch, published: list[Any]
    ) -> None:
        engine = use_engine(monkeypatch)
        self._load(engine, "wf1")

        ExecutionBridge()._on_node_start(NodeStartProcessEvent(node_name="Blur"))

        assert published[-1].workflow_id == "wf1"

    def test_unbound_work_with_several_loaded_is_reported_unattributed_not_dropped(
        self, monkeypatch: pytest.MonkeyPatch, published: list[Any]
    ) -> None:
        engine = use_engine(monkeypatch)
        self._load(engine, "wf0", "wf1")

        ExecutionBridge()._on_node_start(NodeStartProcessEvent(node_name="Blur"))

        assert published[-1].workflow_id == ""


class TestNotificationsOnAnEngineThatNamesEventWorkflows:
    """The workflow comes from the envelope, so it is right for events a worker relays with nothing bound."""

    @pytest.fixture
    def published(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
        sent: list[Any] = []
        monkeypatch.setattr(notify, "publish", sent.append)
        return sent

    @pytest.fixture
    def envelope(self, monkeypatch: pytest.MonkeyPatch) -> EnvelopeWorkflow:
        engine = use_engine(monkeypatch)
        for name in ("wf0", "wf1"):
            engine.open_workflows.open(f"{name}-open")
            loaded_workflow.record(f"{name}-open", name, opened_by_host=True)
        return EnvelopeWorkflow(monkeypatch)

    def test_an_event_relayed_with_nothing_bound_names_its_workflow_while_several_are_loaded(
        self, envelope: EnvelopeWorkflow, published: list[Any]
    ) -> None:
        envelope.current = "wf1-open"

        ExecutionBridge()._on_node_start(NodeStartProcessEvent(node_name="Blur"))

        assert published[-1].workflow_id == "wf1"

    def test_an_event_from_a_workflow_the_host_did_not_load_never_reaches_the_bridge(
        self, envelope: EnvelopeWorkflow
    ) -> None:
        envelope.current = "editor-tab"
        reached: list[Any] = []

        execution_bridge._for_host(reached.append)(NodeStartProcessEvent(node_name="Blur"))

        assert reached == []

    def test_a_node_error_counts_against_the_run_of_the_workflow_it_came_from(self, envelope: EnvelopeWorkflow) -> None:
        bridge = ExecutionBridge()
        envelope.current = "wf0-open"
        bridge._on_node_error(NodeErrorEvent(node_name="Blur", error_message="kaboom"))

        wf0, wf1 = loaded_workflow.resolve("wf0"), loaded_workflow.resolve("wf1")
        assert wf0 is not None
        assert wf1 is not None
        assert (wf0.outcome.node_error, wf1.outcome.node_error) == ("kaboom", "")


class TestConnectRefusal:
    async def test_a_refusal_lists_every_running_workflow(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _engine(monkeypatch, {GetFlowStateRequest: BUSY_FLOW})
        connect_multi_workflow_host()
        await _load_both()

        result = await handle_connect(NukeConnectRequest(client_name="Nuke shot_112"))

        assert isinstance(result, NukeConnectResultFailure)
        assert result.running is True
        assert sorted(result.running_workflow_ids) == ["wf0", "wf1"]
        assert result.workflow_id == "", "one field cannot name two workflows"
        assert "Workflows (" in str(result.result_details)

    async def test_a_version_1_refusal_still_names_the_one_loaded_workflow(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_engine(monkeypatch, {**execute_responses(), GetFlowStateRequest: BUSY_FLOW}, loaded="wf1")
        host_claim.claim("Nuke shot_040", protocol_version=MULTI_WORKFLOW_PROTOCOL_VERSION - 1)

        result = await handle_connect(NukeConnectRequest(client_name="Nuke shot_112"))

        assert isinstance(result, NukeConnectResultFailure)
        assert (result.workflow_id, result.running_workflow_ids) == ("wf1", ["wf1"])
        assert "A workflow (wf1) is running now." in str(result.result_details)
