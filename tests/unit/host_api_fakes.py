"""Engine stand-ins shared by the host API tests.

Every engine request the handlers issue passes through ``nuke_host_api.engine``, so one patch
of that module's ``GriptapeNodes`` symbol is enough to isolate any of them. ``value_types``
resolves macros through its own ``GriptapeNodes`` import instead, patched separately in
``test_value_types.py`` and ``test_macros.py``.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from griptape_nodes.node_library.workflow_registry import WorkflowShape
from griptape_nodes.retained_mode.events.app_events import (
    AppJoinSessionRequest,
    AppJoinSessionResultFailure,
    AppJoinSessionResultSuccess,
    AppLeaveSessionRequest,
    AppLeaveSessionResultSuccess,
    GetEngineNameResultSuccess,
    GetEngineVersionRequest,
    GetEngineVersionResultSuccess,
    OpenWorkflowInfo,
)
from griptape_nodes.retained_mode.events.context_events import (
    CloseWorkflowRequest,
    CloseWorkflowResultSuccess,
    OpenWorkflowRequest,
    OpenWorkflowResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import (
    GetFlowStateRequest,
    GetFlowStateResultSuccess,
    StartFlowRequest,
    StartFlowResultSuccess,
    UnresolveFlowRequest,
    UnresolveFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import (
    GetTopLevelFlowRequest,
    GetTopLevelFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.parameter_events import (
    GetParameterValueRequest,
    GetParameterValueResultSuccess,
    SetParameterValueRequest,
    SetParameterValueResultSuccess,
)
from griptape_nodes.retained_mode.events.workflow_events import (
    GetWorkflowShapeRequest,
    GetWorkflowShapeResultSuccess,
    ImportWorkflowRequest,
    ImportWorkflowResultSuccess,
    ListAllWorkflowsRequest,
    ListAllWorkflowsResultSuccess,
    RunWorkflowFromRegistryRequest,
    RunWorkflowFromRegistryResultSuccess,
)
from griptape_nodes.retained_mode.runtime.binding import bound_workflow

from nuke_host_api import engine, host_claim, loaded_workflow
from nuke_host_api.protocol import MULTI_WORKFLOW_PROTOCOL_VERSION

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

SHAPE = {
    "inputs": {
        "Start Flow": {
            "exec_out": {"type": "parametercontroltype"},
            "topic": {
                "type": "str",
                "default_value": "a quiet harbour at dusk",
                "tooltip": "What the shot is about.",
                "settable": True,
                "ui_options": {"display_name": "Topic"},
            },
            "plate": {"type": "ImageUrlArtifact", "default_value": None, "tooltip": "", "settable": False},
        }
    },
    "outputs": {
        "End Flow": {
            "exec_in": {"type": "parametercontroltype"},
            "was_successful": {"type": "bool"},
            "mixed_audio": {"type": "AudioUrlArtifact"},
        }
    },
}

WORKFLOW_TABLE = {"wf1": {"name": "WF One", "description": "d", "workflow_shape": SHAPE}}

IDLE_FLOW = GetFlowStateResultSuccess(control_nodes=[], resolving_nodes=[], involved_nodes=[], result_details="idle")

ENGINE_VERSION = GetEngineVersionResultSuccess(major=0, minor=97, patch=0, result_details="ok")

ENGINE_NAME = GetEngineNameResultSuccess(engine_name="Engine One", result_details="ok")


@dataclass
class FakeWorkflow:
    """Stands in for a ``WorkflowRuntime``, which the library reads only for its id."""

    workflow_id: str


class FakeOpenWorkflows:
    def __init__(self) -> None:
        self.by_id: dict[str, FakeWorkflow] = {}

    def open(self, workflow_id: str) -> FakeWorkflow:
        self.by_id[workflow_id] = FakeWorkflow(workflow_id)
        return self.by_id[workflow_id]

    def close(self, workflow_id: str) -> None:
        self.by_id.pop(workflow_id, None)

    def find(self, workflow_id: str) -> FakeWorkflow | None:
        return self.by_id.get(workflow_id)

    def all_open(self) -> list[FakeWorkflow]:
        return list(self.by_id.values())


class FakeEngine:
    """Dispatches ahandle_request by request type, recording call order and the workflow each named.

    A response may be a real result instance, reused for every call of that type, or a
    callable that receives the request and computes one, needed when the same request
    type is issued more than once with different outcomes (e.g. one SetParameterValueRequest
    per input).

    """

    def __init__(
        self,
        responses: dict[type, Any] | None = None,
        *,
        session_id: str = "session-abc",
        engine_id: str = "engine-xyz",
        suspends: bool = False,
    ) -> None:
        self._responses = responses or {}
        self._session_id = session_id
        self._engine_id = engine_id
        self._suspends = suspends
        self.requests: list[Any] = []
        # The id of the workflow each request in ``requests`` was bound to, None when unbound.
        self.named: list[str | None] = []
        self.open_workflows = FakeOpenWorkflows()
        # What the engine's session would list, kept in attach order like the real manager.
        self.session_clients: list[tuple[str, str]] = []

    async def ahandle_request(self, request: Any) -> Any:
        if self._suspends:
            await asyncio.sleep(0)
        self.requests.append(request)
        self.named.append(getattr(bound_workflow.get(), "workflow_id", None))
        if type(request) not in self._responses:
            # Session verbs mirror the engine unless a test overrides them: a join refuses when
            # the named session is not the active one, else lists a named client.
            if isinstance(request, AppJoinSessionRequest):
                if not self._session_id or request.session_id != self._session_id:
                    return AppJoinSessionResultFailure(result_details="not the active session")
                if request.client_id:
                    self.session_clients = [c for c in self.session_clients if c[0] != request.client_id]
                    self.session_clients.append((request.client_id, request.client_type))
                return AppJoinSessionResultSuccess(session_id=self._session_id, result_details="ok")
            if isinstance(request, AppLeaveSessionRequest):
                self.session_clients = [c for c in self.session_clients if c[0] != request.client_id]
                return AppLeaveSessionResultSuccess(result_details="ok")
            # Opening and closing mirror the engine: a load opens the workflow under `<name>-open`.
            if isinstance(request, RunWorkflowFromRegistryRequest):
                opened = self.open_workflows.open(f"{request.workflow_name}-open")
                return RunWorkflowFromRegistryResultSuccess(workflow_id=opened.workflow_id, result_details="loaded")
            if isinstance(request, OpenWorkflowRequest):
                open_id = f"{request.workflow_name}-open"
                already_open = self.open_workflows.find(open_id) is not None
                self.open_workflows.open(open_id)
                info = OpenWorkflowInfo(
                    workflow_id=open_id,
                    name=str(request.workflow_name),
                    display_name=str(request.workflow_name),
                    workflow_file_path=None,
                    is_saved=True,
                    has_active_flow=True,
                    description=None,
                    image=None,
                    is_template=False,
                )
                return OpenWorkflowResultSuccess(open_workflow=info, already_open=already_open, result_details="opened")
            # The live graph of every open workflow declares SHAPE unless a test says otherwise.
            if isinstance(request, GetWorkflowShapeRequest):
                return GetWorkflowShapeResultSuccess(workflow_shape=WorkflowShape(**SHAPE), result_details="shape")
            if isinstance(request, CloseWorkflowRequest):
                self.open_workflows.close(request.workflow_id)
                return CloseWorkflowResultSuccess(
                    workflow_id=request.workflow_id, already_closed=False, result_details="closed"
                )
        response = self._responses.get(type(request))
        if response is None:
            msg = f"FakeEngine has no response configured for {type(request).__name__}"
            raise AssertionError(msg)
        return response(request) if callable(response) else response

    def get_instance(self) -> FakeEngine:
        return self

    @contextmanager
    def bind_workflow(self, workflow: Any) -> Iterator[None]:
        token = bound_workflow.set(workflow)
        try:
            yield
        finally:
            bound_workflow.reset(token)

    def named_for(self, request_type: type) -> list[str | None]:
        """The workflow each request of this type named, in call order."""
        return [name for request, name in zip(self.requests, self.named, strict=True) if type(request) is request_type]

    def get_session_id(self) -> str:
        return self._session_id

    def get_engine_id(self) -> str:
        return self._engine_id


def use_engine(
    monkeypatch: pytest.MonkeyPatch,
    responses: dict[type, Any] | None = None,
    *,
    loaded: str | None = None,
    **kwargs: Any,
) -> FakeEngine:
    """Install a fake as the one engine the library can reach, and hand it back for assertions.

    `loaded` names a workflow the host loaded before the test, which the fake opens as `<name>-open`.
    """
    fake = FakeEngine(responses, **kwargs)
    monkeypatch.setattr(engine, "GriptapeNodes", fake)
    if loaded is not None:
        fake.open_workflows.open(f"{loaded}-open")
        loaded_workflow.record(f"{loaded}-open", loaded, opened_by_host=True)
    return fake


def respond_to_get_value(request: GetParameterValueRequest) -> Any:
    """Answer a value read for every data parameter in ``SHAPE``.

    Raises on anything else, so a verb that reads a parameter it was never told about fails
    loudly rather than being handed a plausible value.
    """
    answers: dict[str, tuple[str, Any]] = {
        "topic": ("str", "a quiet harbour at dusk"),
        "plate": ("ImageUrlArtifact", None),
        "was_successful": ("bool", True),
        "mixed_audio": ("AudioUrlArtifact", "/show/audio/mix.mp3"),
    }
    if request.parameter_name not in answers:
        msg = f"no fake response configured for parameter '{request.parameter_name}'"
        raise AssertionError(msg)
    declared_type, value = answers[request.parameter_name]
    return GetParameterValueResultSuccess(
        input_types=[declared_type],
        type=declared_type,
        output_type=declared_type,
        value=value,
        result_details="ok",
    )


def execute_responses(overrides: dict[type, Any] | None = None) -> dict[type, Any]:
    """Engine responses for a clean execute, so each test overrides only what it is about.

    Execute preflights before it touches an input: it refuses to start over a run in progress, and
    reads which parameters the loaded workflow may set.
    """
    responses: dict[type, Any] = {
        ListAllWorkflowsRequest: ListAllWorkflowsResultSuccess(workflows=WORKFLOW_TABLE, result_details="ok"),
        GetFlowStateRequest: IDLE_FLOW,
        SetParameterValueRequest: lambda req: SetParameterValueResultSuccess(
            finalized_value=req.value, data_type="str", result_details="set", altered_workflow_state=True
        ),
        GetTopLevelFlowRequest: GetTopLevelFlowResultSuccess(flow_name="main", result_details="ok"),
        StartFlowRequest: StartFlowResultSuccess(result_details="started"),
        UnresolveFlowRequest: UnresolveFlowResultSuccess(result_details="unresolved"),
        GetEngineVersionRequest: ENGINE_VERSION,
    }
    responses.update(overrides or {})
    return responses


def load_responses(overrides: dict[type, Any] | None = None) -> dict[type, Any]:
    """Engine responses for a clean load, including the per-parameter value reads.

    Every declared parameter answers, so a test about an unreadable one overrides
    ``GetParameterValueRequest`` with a callable that refuses the parameter it cares about.
    """
    responses: dict[type, Any] = {
        GetFlowStateRequest: IDLE_FLOW,
        GetTopLevelFlowRequest: GetTopLevelFlowResultSuccess(flow_name="main", result_details="ok"),
        ListAllWorkflowsRequest: ListAllWorkflowsResultSuccess(workflows=WORKFLOW_TABLE, result_details="ok"),
        ImportWorkflowRequest: ImportWorkflowResultSuccess(workflow_name="wf1", result_details="imported"),
        GetParameterValueRequest: respond_to_get_value,
    }
    responses.update(overrides or {})
    return responses


def connect_multi_workflow_host() -> None:
    """Hold the claim as a host that negotiated the multi-workflow protocol version."""
    host_claim.claim("multi-workflow test host", protocol_version=MULTI_WORKFLOW_PROTOCOL_VERSION)


class EnvelopeWorkflow:
    """Stands in for an engine whose listeners can read each event's workflow, set as `current`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.current: str | None = None
        monkeypatch.setattr(engine, "_envelope_workflow_id", lambda: self.current)
