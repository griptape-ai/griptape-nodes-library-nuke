"""Tests for the outbound event bridge.

Two properties matter. Subscriptions must be symmetric, because a bridge that installs
more listeners than it removes duplicates every notification a host receives. And values
must be normalized before they leave, because the live path is where a host would
otherwise meet raw engine artifacts.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from griptape.artifacts import ImageUrlArtifact
from griptape_nodes.retained_mode.events.base_events import AppEvent, ExecutionEvent
from griptape_nodes.retained_mode.events.execution_events import (
    ControlFlowCancelledEvent,
    ControlFlowResolvedEvent,
    InvolvedNodesEvent,
    NodeErrorEvent,
    NodeResolvedEvent,
    NodeStartProcessEvent,
    ParameterValueUpdateEvent,
)
from griptape_nodes.retained_mode.runtime.binding import bound_workflow

from nuke_host_api import execution_bridge, loaded_workflow, notify, run_outcome
from nuke_host_api.events import (
    NukeExecutionNodesEvent,
    NukeExecutionStateEvent,
    NukeNodeStateEvent,
    NukeParameterValueEvent,
)
from nuke_host_api.execution_bridge import ExecutionBridge
from nuke_host_api.protocol import ExecutionState, NodeState, ValueType
from nuke_host_api.value_types import CONTROL_PARAM_TYPE
from nuke_nodes import nuke_library_advanced
from nuke_nodes.nuke_library_advanced import NukeLibraryAdvanced
from tests.unit.host_api_fakes import FakeWorkflow, names_event_workflows, use_engine

if TYPE_CHECKING:
    from collections.abc import Iterator


class FakeEventManager:
    """Records subscriptions and emitted events."""

    def __init__(self) -> None:
        self.listeners: dict[type, set] = {}
        self.emitted: list[Any] = []
        self.with_envelope: dict[Any, bool] = {}

    def add_listener_to_execution_event(self, event_type: type, callback: Any, *, with_envelope: bool = False) -> None:
        self.listeners.setdefault(event_type, set()).add(callback)
        self.with_envelope[callback] = with_envelope

    def remove_listener_for_execution_event(self, event_type: type, callback: Any) -> None:
        self.listeners.get(event_type, set()).discard(callback)

    def put_event(self, event: Any) -> None:
        self.emitted.append(event)

    @property
    def listener_count(self) -> int:
        return sum(len(callbacks) for callbacks in self.listeners.values())

    def payloads(self) -> list[Any]:
        return [event.payload for event in self.emitted if isinstance(event, AppEvent)]


class FakeEngine:
    def __init__(self, event_manager: FakeEventManager) -> None:
        self._event_manager = event_manager

    def EventManager(self) -> FakeEventManager:  # noqa: N802
        return self._event_manager

    def ContextManager(self) -> SimpleNamespace:  # noqa: N802
        return SimpleNamespace(get_current_workflow_name=lambda: "")


@pytest.fixture
def event_manager(monkeypatch: pytest.MonkeyPatch) -> FakeEventManager:
    manager = FakeEventManager()
    fake_engine = FakeEngine(manager)
    monkeypatch.setattr(execution_bridge, "GriptapeNodes", fake_engine)
    # _emit routes through notify.publish, which reads its own GriptapeNodes binding.
    monkeypatch.setattr(notify, "GriptapeNodes", fake_engine)
    return manager


class TestSubscriptionLifecycle:
    def test_install_subscribes_every_declared_event(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        assert event_manager.listener_count == len(bridge._subscriptions())

    def test_uninstall_removes_everything_install_added(self, event_manager: FakeEventManager) -> None:
        """The asymmetry that made a host receive every notification twice, then thrice.

        The engine deregisters request handlers on unload but not execution event
        listeners, so a reload without this leaves the previous bridge subscribed.
        """
        bridge = ExecutionBridge()
        bridge.install()
        bridge.uninstall()
        assert event_manager.listener_count == 0

    def test_install_is_idempotent(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        bridge.install()
        assert event_manager.listener_count == len(bridge._subscriptions())

    def test_uninstall_before_install_is_harmless(self, event_manager: FakeEventManager) -> None:
        ExecutionBridge().uninstall()
        assert event_manager.listener_count == 0

    def test_reinstall_after_uninstall_works(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        bridge.uninstall()
        bridge.install()
        assert event_manager.listener_count == len(bridge._subscriptions())

    def test_two_bridges_do_not_share_subscriptions(self, event_manager: FakeEventManager) -> None:
        """Two loaded copies double the stream, which is why unload must tear down."""
        first, second = ExecutionBridge(), ExecutionBridge()
        first.install()
        second.install()
        assert event_manager.listener_count == 2 * len(first._subscriptions())
        first.uninstall()
        assert event_manager.listener_count == len(second._subscriptions())


class TestProcessBridgeLifecycle:
    """The bridge's subscription is engine-global, so when it installs is a real decision."""

    @pytest.fixture(autouse=True)
    def _leave_it_uninstalled(self, event_manager: FakeEventManager) -> Iterator[None]:  # noqa: ARG002
        """The process bridge is shared, so a test that installs it must put it back.

        Depends on ``event_manager`` so this finalizer runs before that fixture's
        monkeypatch is undone. Without it, uninstall reaches the real engine and boots it.
        """
        yield
        execution_bridge.uninstall()

    def test_loading_the_library_does_not_subscribe(
        self, event_manager: FakeEventManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The whole point of the latch.

        An engine that merely has this library installed, with no transport enabled for a
        host to arrive on, must not pay to translate and re-emit every execution event it
        runs. So the real load hook is driven here, and nothing in it may subscribe.
        """
        registered: list[object] = []

        class FakeLibraryManager:
            def on_register_event_handler(self, **kwargs: Any) -> None:
                registered.append(kwargs["request_type"])

        class FakeGriptapeNodes:
            @staticmethod
            def LibraryManager() -> FakeLibraryManager:  # noqa: N802
                return FakeLibraryManager()

        monkeypatch.setattr(nuke_library_advanced, "GriptapeNodes", FakeGriptapeNodes)
        library_data = SimpleNamespace(name="Nuke Nodes Library")

        NukeLibraryAdvanced().after_library_nodes_loaded(library_data, None)  # type: ignore[arg-type]

        assert registered, "the load hook must still register the publish handler"
        assert not execution_bridge.is_installed()
        assert not any(event_manager.listeners.values())

    def test_a_host_connecting_subscribes(self, event_manager: FakeEventManager) -> None:
        execution_bridge.ensure_installed()

        assert execution_bridge.is_installed()
        assert any(event_manager.listeners.values())

    def test_repeated_connects_do_not_duplicate_listeners(self, event_manager: FakeEventManager) -> None:
        """A host may connect repeatedly, and each reconnect must not add another listener set.

        Duplicate subscriptions are the failure this guards: a host would receive every
        notification twice, then three times.
        """
        execution_bridge.ensure_installed()
        after_first = {event: set(callbacks) for event, callbacks in event_manager.listeners.items()}

        execution_bridge.ensure_installed()
        execution_bridge.ensure_installed()

        assert {event: set(callbacks) for event, callbacks in event_manager.listeners.items()} == after_first

    def test_library_unload_removes_every_listener(self, event_manager: FakeEventManager) -> None:
        execution_bridge.ensure_installed()
        execution_bridge.uninstall()

        assert not execution_bridge.is_installed()
        assert not any(event_manager.listeners.values()), "a listener outlived the bridge that added it"

    def test_unload_without_any_host_having_connected_is_a_no_op(self, event_manager: FakeEventManager) -> None:
        """Library unload calls this unconditionally, including when no host ever connected."""
        execution_bridge.uninstall()
        assert not any(event_manager.listeners.values())


class TestTranslation:
    def test_node_start_becomes_running(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        bridge._on_node_start(NodeStartProcessEvent(node_name="Blur"), loaded_workflow.unattributed())
        payload = event_manager.payloads()[-1]
        assert isinstance(payload, NukeNodeStateEvent)
        assert payload.node_name == "Blur"
        assert payload.state == NodeState.RUNNING

    def test_node_error_carries_the_message(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        bridge._on_node_error(NodeErrorEvent(node_name="Blur", error_message="kaboom"), loaded_workflow.unattributed())
        payload = event_manager.payloads()[-1]
        assert payload.state == NodeState.FAILED
        assert payload.detail == "kaboom"

    def test_parameter_values_are_normalized_before_they_leave(self, event_manager: FakeEventManager) -> None:
        """The live path must not hand a host a raw artifact."""
        bridge = ExecutionBridge()
        bridge.install()
        bridge._on_parameter_value(
            ParameterValueUpdateEvent(
                node_name="Read",
                parameter_name="image",
                data_type="ImageUrlArtifact",
                value=ImageUrlArtifact("/workspace/outputs/a.png"),
            ),
            loaded_workflow.unattributed(),
        )
        payload = event_manager.payloads()[-1]
        assert isinstance(payload, NukeParameterValueEvent)
        assert payload.value["value_type"] == ValueType.IMAGE
        assert payload.value["value"] == {
            "path": "/workspace/outputs/a.png",
            "format": "png",
            "first": None,
            "last": None,
        }

    def test_a_value_with_no_host_form_is_not_forwarded(self, event_manager: FakeEventManager) -> None:
        """A bulk read reports it as unavailable with a reason; a notification has nowhere to put one."""
        bridge = ExecutionBridge()
        bridge.install()
        before = len(event_manager.payloads())
        bridge._on_parameter_value(
            ParameterValueUpdateEvent(
                node_name="Read",
                parameter_name="image",
                data_type="ImageUrlArtifact",
                value=ImageUrlArtifact("https://cdn.example.com/a.png"),
            ),
            loaded_workflow.unattributed(),
        )
        assert len(event_manager.payloads()) == before

    def test_a_control_flow_parameter_update_is_not_forwarded(self, event_manager: FakeEventManager) -> None:
        """The engine streams a value update for exec_in like any other parameter.

        Forwarding it would contradict describe_workflow, which never lists control parameters,
        and would type execution wiring as GTText, since the normalizer has no case for a
        control type. Observed live before this was filtered: a host received
        'End Flow.exec_in' as a GTText value.
        """
        bridge = ExecutionBridge()
        bridge.install()
        before = len(event_manager.payloads())
        bridge._on_parameter_value(
            ParameterValueUpdateEvent(
                node_name="End Flow",
                parameter_name="exec_in",
                data_type=CONTROL_PARAM_TYPE,
                value=None,
            ),
            loaded_workflow.unattributed(),
        )
        assert len(event_manager.payloads()) == before, "execution wiring must not reach a host"

    def test_an_editor_run_that_resolves_cleanly_succeeds_once(self, event_manager: FakeEventManager) -> None:
        """Values are read on demand, not gathered inside a callback, so the verdict carries none."""
        bridge = ExecutionBridge()
        bridge.install()
        bridge._on_flow_resolved(
            ControlFlowResolvedEvent(end_node_name="Execute Python_1", parameter_output_values={"x": 1}),
            loaded_workflow.unattributed(),
        )
        verdicts = [p for p in event_manager.payloads() if isinstance(p, NukeExecutionStateEvent)]
        assert len(verdicts) == 1
        assert verdicts[0].state == ExecutionState.SUCCEEDED
        assert verdicts[0].terminal_node == "Execute Python_1"
        assert not hasattr(verdicts[0], "outputs")

    def test_an_editor_run_with_a_node_error_fails_with_its_message(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        bridge._on_node_error(NodeErrorEvent(node_name="Blur", error_message="kaboom"), loaded_workflow.unattributed())
        bridge._on_flow_resolved(
            ControlFlowResolvedEvent(end_node_name="Blur", parameter_output_values={}), loaded_workflow.unattributed()
        )
        verdicts = [p for p in event_manager.payloads() if isinstance(p, NukeExecutionStateEvent)]
        assert [v.state for v in verdicts] == [ExecutionState.FAILED]
        assert verdicts[0].detail == "kaboom"

    def test_a_node_error_does_not_outlive_its_runs_verdict(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        bridge._on_node_error(NodeErrorEvent(node_name="Blur", error_message="kaboom"), loaded_workflow.unattributed())
        bridge._on_flow_resolved(
            ControlFlowResolvedEvent(end_node_name="Blur", parameter_output_values={}), loaded_workflow.unattributed()
        )
        bridge._on_flow_resolved(
            ControlFlowResolvedEvent(end_node_name="Blur", parameter_output_values={}), loaded_workflow.unattributed()
        )
        assert event_manager.payloads()[-1].state == ExecutionState.SUCCEEDED

    def test_an_editor_cancel_reports_cancelled(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        bridge._on_flow_cancelled(
            ControlFlowCancelledEvent(result_details="user stopped it"), loaded_workflow.unattributed()
        )
        payload = event_manager.payloads()[-1]
        assert payload.state == ExecutionState.CANCELLED
        assert "user stopped it" in payload.detail

    def test_a_host_run_leaves_the_verdict_to_its_start(self, event_manager: FakeEventManager) -> None:
        """The engine's cancel path fires resolved then cancelled; only the start's answer ends a host run."""
        bridge = ExecutionBridge()
        bridge.install()
        run_outcome.begin_host_run(loaded_workflow.unattributed().outcome, frozenset())
        bridge._on_flow_resolved(
            ControlFlowResolvedEvent(end_node_name="End", parameter_output_values={}), loaded_workflow.unattributed()
        )
        bridge._on_flow_cancelled(ControlFlowCancelledEvent(), loaded_workflow.unattributed())
        assert not any(isinstance(p, NukeExecutionStateEvent) for p in event_manager.payloads())
        assert run_outcome.conclude(loaded_workflow.unattributed().outcome, None, "").state == ExecutionState.CANCELLED

    def test_a_host_run_succeeds_when_the_bridge_sees_its_end_node_resolve(
        self, event_manager: FakeEventManager
    ) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        run_outcome.begin_host_run(loaded_workflow.unattributed().outcome, frozenset({"End Flow"}))
        bridge._on_node_resolved(
            NodeResolvedEvent(node_name="End Flow", parameter_output_values={}, node_type="NukeEndFlow"),
            loaded_workflow.unattributed(),
        )
        assert run_outcome.conclude(loaded_workflow.unattributed().outcome, None, "").state == ExecutionState.SUCCEEDED

    def test_involved_nodes_are_forwarded_as_the_progress_denominator(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        bridge._on_involved_nodes(
            InvolvedNodesEvent(involved_nodes=["Start Flow", "Blur", "End Flow"]), loaded_workflow.unattributed()
        )
        payload = event_manager.payloads()[-1]
        assert isinstance(payload, NukeExecutionNodesEvent)
        assert payload.involved_nodes == ["Start Flow", "Blur", "End Flow"]

    def test_involved_nodes_forwards_an_empty_set_too(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()
        bridge._on_involved_nodes(InvolvedNodesEvent(involved_nodes=[]), loaded_workflow.unattributed())
        payload = event_manager.payloads()[-1]
        assert isinstance(payload, NukeExecutionNodesEvent)
        assert payload.involved_nodes == []

    def test_notifications_are_wrapped_in_app_events(self, event_manager: FakeEventManager) -> None:
        """AppEvent via put_event is the only path that reaches IPC.

        broadcast_app_event notifies in-process listeners only and never reaches a host.
        """
        bridge = ExecutionBridge()
        bridge.install()
        bridge._on_node_start(NodeStartProcessEvent(node_name="Blur"), loaded_workflow.unattributed())
        assert all(isinstance(event, AppEvent) for event in event_manager.emitted)


def _deliver(event_manager: FakeEventManager, event: Any, workflow_id: str | None = None) -> None:
    """Fan an event out to the installed listeners, as the engine's event manager does.

    A listener that asked is called with the event's envelope, which names ``workflow_id``.
    """
    for listener in list(event_manager.listeners.get(type(event), ())):
        if event_manager.with_envelope[listener]:
            listener(ExecutionEvent(payload=event, open_workflow_id=workflow_id))
        else:
            listener(event)


class TestOtherOpenWorkflows:
    def test_events_from_another_open_workflow_do_not_reach_the_host(
        self, event_manager: FakeEventManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An editor tab's run is not the host's run, and its verdict must not read as one."""
        use_engine(monkeypatch).open_workflows.open("wf1-open")
        loaded_workflow.record("wf1-open", "wf1", opened_by_host=True)
        ExecutionBridge().install()

        token = bound_workflow.set(FakeWorkflow("editor-tab"))  # type: ignore[arg-type]
        try:
            _deliver(event_manager, NodeStartProcessEvent(node_name="Blur"))
            _deliver(event_manager, ControlFlowResolvedEvent(end_node_name="End", parameter_output_values={}))
        finally:
            bound_workflow.reset(token)

        assert event_manager.payloads() == []

    def test_events_from_the_hosts_workflow_reach_the_host(
        self, event_manager: FakeEventManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_engine(monkeypatch).open_workflows.open("wf1-open")
        loaded_workflow.record("wf1-open", "wf1", opened_by_host=True)
        ExecutionBridge().install()

        token = bound_workflow.set(FakeWorkflow("wf1-open"))  # type: ignore[arg-type]
        try:
            _deliver(event_manager, NodeStartProcessEvent(node_name="Blur"))
        finally:
            bound_workflow.reset(token)

        assert [p.node_name for p in event_manager.payloads()] == ["Blur"]

    def test_events_from_another_workflow_do_not_reach_the_host_once_its_workflow_is_closed_elsewhere(
        self, event_manager: FakeEventManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Verbs then report nothing loaded, so another workflow's run is not the host's either."""
        use_engine(monkeypatch)
        loaded_workflow.record("closed-in-editor", "wf0", opened_by_host=True)
        ExecutionBridge().install()

        token = bound_workflow.set(FakeWorkflow("editor-tab"))  # type: ignore[arg-type]
        try:
            _deliver(event_manager, NodeStartProcessEvent(node_name="Blur"))
            _deliver(event_manager, ControlFlowResolvedEvent(end_node_name="End", parameter_output_values={}))
        finally:
            bound_workflow.reset(token)

        assert event_manager.payloads() == []

    def test_a_verdict_is_still_published_when_no_workflow_is_loaded(self, event_manager: FakeEventManager) -> None:
        bridge = ExecutionBridge()
        bridge.install()

        bridge._on_flow_resolved(
            ControlFlowResolvedEvent(end_node_name="End", parameter_output_values={}), loaded_workflow.unattributed()
        )

        verdict = event_manager.payloads()[-1]
        assert isinstance(verdict, NukeExecutionStateEvent)
        assert verdict.state == ExecutionState.SUCCEEDED


class TestOnAnEngineThatNamesEventWorkflows:
    """The bridge asks to be called with each event's workflow, so the binding no longer matters."""

    @pytest.fixture(autouse=True)
    def _engine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        names_event_workflows(monkeypatch)
        fake = use_engine(monkeypatch)
        for name in ("wf0", "wf1"):
            fake.open_workflows.open(f"{name}-open")
            loaded_workflow.record(f"{name}-open", name, opened_by_host=True)

    def test_install_asks_for_the_envelope_on_every_listener(self, event_manager: FakeEventManager) -> None:
        ExecutionBridge().install()

        assert event_manager.with_envelope
        assert all(event_manager.with_envelope.values())

    def test_an_event_relayed_with_nothing_bound_names_its_workflow_while_several_are_loaded(
        self, event_manager: FakeEventManager
    ) -> None:
        ExecutionBridge().install()

        _deliver(event_manager, NodeStartProcessEvent(node_name="Blur"), "wf1-open")

        assert [(p.node_name, p.workflow_id) for p in event_manager.payloads()] == [("Blur", "wf1")]

    def test_the_binding_is_ignored_when_the_event_names_another_workflow(
        self, event_manager: FakeEventManager
    ) -> None:
        ExecutionBridge().install()

        token = bound_workflow.set(FakeWorkflow("wf1-open"))  # type: ignore[arg-type]
        try:
            _deliver(event_manager, NodeStartProcessEvent(node_name="Blur"), "editor-tab")
        finally:
            bound_workflow.reset(token)

        assert event_manager.payloads() == []

    def test_an_event_that_belongs_to_no_workflow_does_not_reach_the_host(
        self, event_manager: FakeEventManager
    ) -> None:
        ExecutionBridge().install()

        _deliver(event_manager, NodeStartProcessEvent(node_name="Blur"), None)

        assert event_manager.payloads() == []

    def test_a_node_error_counts_against_the_run_of_the_workflow_it_came_from(
        self, event_manager: FakeEventManager
    ) -> None:
        ExecutionBridge().install()

        _deliver(event_manager, NodeErrorEvent(node_name="Blur", error_message="kaboom"), "wf0-open")

        wf0, wf1 = loaded_workflow.resolve("wf0"), loaded_workflow.resolve("wf1")
        assert wf0 is not None
        assert wf1 is not None
        assert (wf0.outcome.node_error, wf1.outcome.node_error) == ("kaboom", "")


class TestOnAnEngineThatCannotNameEventWorkflows:
    def test_install_registers_listeners_the_way_that_engine_accepts(self, event_manager: FakeEventManager) -> None:
        ExecutionBridge().install()

        assert event_manager.with_envelope
        assert not any(event_manager.with_envelope.values())
