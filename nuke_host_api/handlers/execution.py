from __future__ import annotations

from griptape_nodes.retained_mode.events.execution_events import (
    UnresolveFlowRequest,
    UnresolveFlowResultSuccess,
)

from nuke_host_api import engine, flow_run, loaded_workflow, parameter_values, run_outcome, shape
from nuke_host_api.dispatch import failure, verb
from nuke_host_api.events import (
    NukeCancelExecutionRequest,
    NukeCancelExecutionResultFailure,
    NukeCancelExecutionResultSuccess,
    NukeExecuteWorkflowRequest,
    NukeExecuteWorkflowResultFailure,
    NukeExecuteWorkflowResultSuccess,
    NukeGetExecutionStateRequest,
    NukeGetExecutionStateResultFailure,
    NukeGetExecutionStateResultSuccess,
)
from nuke_host_api.loaded_workflow import AmbiguousWorkflowError


def _ambiguous_because() -> str:
    return "more than one workflow is loaded; name one with workflow_id."


def _not_loaded_because(workflow_id: str) -> str:
    others = loaded_workflow.all_loaded()
    if workflow_id and others:
        named = " or ".join(f"'{loaded.name}'" for loaded in others)
        return f"the engine has {named} loaded, not '{workflow_id}'. Load it with NukeLoadWorkflowRequest first."
    return "no workflow is loaded, so there is nothing to run. Load one with NukeLoadWorkflowRequest."


@verb(NukeExecuteWorkflowRequest)
async def handle_execute_workflow(
    request: NukeExecuteWorkflowRequest,
) -> NukeExecuteWorkflowResultSuccess | NukeExecuteWorkflowResultFailure:
    """Refuse a second concurrent run of the same workflow because engine events carry no execution ID."""
    try:
        loaded = loaded_workflow.resolve(request.workflow_id)
    except AmbiguousWorkflowError:
        return failure(
            NukeExecuteWorkflowResultFailure,
            attempted=_attempted(request),
            because=_ambiguous_because(),
            error=ValueError,
            workflow_id=request.workflow_id,
        )
    if loaded is None:
        return failure(
            NukeExecuteWorkflowResultFailure,
            attempted=_attempted(request),
            because=_not_loaded_because(request.workflow_id),
            workflow_id=request.workflow_id,
        )

    with flow_run.reserve(loaded.open_id) as reserved:
        if reserved and not await loaded_workflow.running(loaded.open_id):
            return await _start_loaded_workflow(request, loaded)

    return failure(
        NukeExecuteWorkflowResultFailure,
        attempted=_attempted(request),
        because=(
            f"'{loaded.name}' is already executing or loading. Wait for it to "
            "finish, or cancel a run with NukeCancelExecutionRequest, then retry."
        ),
        workflow_id=loaded.name,
    )


def _attempted(request: NukeExecuteWorkflowRequest) -> str:
    return f"to execute workflow '{request.workflow_id}'" if request.workflow_id else "to execute the loaded workflow"


async def _start_loaded_workflow(
    request: NukeExecuteWorkflowRequest, loaded: loaded_workflow.LoadedWorkflow
) -> NukeExecuteWorkflowResultSuccess | NukeExecuteWorkflowResultFailure:
    attempted = _attempted(request)
    loaded_id = loaded.name

    declared_shape = await loaded_workflow.declared_shape(loaded.open_id)
    declared = shape.input_parameter_types(declared_shape)

    # Shapeless graphs remain executable when no inputs need validation.
    # Hosts may group by node and send {"Start Flow": {}}, which carries nothing to validate.
    if not parameter_values.carries_no_values(request.inputs):
        refusal = parameter_values.unaddressable_inputs_reason(
            loaded_id, declared, no_inputs_remedy="send no inputs to run the graph as it stands"
        )
        if refusal is not None:
            return failure(
                NukeExecuteWorkflowResultFailure,
                attempted=attempted,
                because=refusal.because,
                error=refusal.error,
                workflow_id=loaded_id,
            )

    flow_name = await loaded_workflow.flow_name(loaded.open_id)
    if flow_name is None:
        return failure(
            NukeExecuteWorkflowResultFailure,
            attempted=attempted,
            because="the loaded workflow has no top-level flow to start.",
            workflow_id=loaded_id,
        )

    applied, rejected = await parameter_values.apply_inputs(request.inputs, declared)

    # Running a resolved graph resolves nothing, so a failed unresolve would report a run that
    # returned the previous run's values.
    if request.unresolve_first:
        unresolved = await engine.request(UnresolveFlowRequest(flow_name=flow_name), UnresolveFlowResultSuccess)
        if unresolved.value is None:
            return failure(
                NukeExecuteWorkflowResultFailure,
                attempted=attempted,
                because=(
                    "the engine would not unresolve the flow, so the run would have reused "
                    f"resolved values. {unresolved.details}"
                ),
                workflow_id=loaded_id,
                applied_inputs=applied,
                rejected_inputs=rejected,
            )

    flow_run.start(flow_name, loaded.open_id, loaded_id, shape.end_node_names(declared_shape))

    return NukeExecuteWorkflowResultSuccess(
        workflow_id=loaded_id,
        applied_inputs=applied,
        rejected_inputs=rejected,
        result_details=f"Started workflow '{loaded_id}'{' from unresolved' if request.unresolve_first else ''}.",
    )


@verb(NukeGetExecutionStateRequest)
async def handle_get_execution_state(
    request: NukeGetExecutionStateRequest,
) -> NukeGetExecutionStateResultSuccess | NukeGetExecutionStateResultFailure:
    """Read live flow state so reconnects do not depend on missed notifications."""
    attempted = "to read the engine's execution state"

    try:
        loaded = loaded_workflow.resolve(request.workflow_id)
    except AmbiguousWorkflowError:
        return failure(
            NukeGetExecutionStateResultFailure, attempted=attempted, because=_ambiguous_because(), error=ValueError
        )
    if loaded is None:
        return failure(
            NukeGetExecutionStateResultFailure,
            attempted=attempted,
            because="no workflow is loaded, so there is no flow to report on. Load one with NukeLoadWorkflowRequest.",
        )

    flow_name = await loaded_workflow.flow_name(loaded.open_id)
    if flow_name is None:
        return failure(
            NukeGetExecutionStateResultFailure,
            attempted=attempted,
            because="the loaded workflow has no top-level flow to report on.",
        )

    state = await engine.flow_state(flow_name)
    if state.value is None:
        return failure(
            NukeGetExecutionStateResultFailure,
            attempted=attempted,
            because=f"the engine could not report it. {state.details}",
        )

    active = list(state.value.resolving_nodes)
    involved = list(state.value.involved_nodes)
    # A reserved or detached start is running before the engine reports a node.
    running = flow_run.pending(loaded.open_id) or engine.flow_is_running(state.value)

    last = run_outcome.last(loaded.open_id, loaded.name)

    return NukeGetExecutionStateResultSuccess(
        running=running,
        active_nodes=active,
        involved_nodes=involved,
        workflow_id=loaded.name,
        last_outcome=last.state if last else "",
        last_outcome_detail=last.detail if last else "",
        result_details=f"Engine is {'running' if running else 'idle'} with {len(involved)} node(s) involved.",
    )


@verb(NukeCancelExecutionRequest)
async def handle_cancel_execution(
    request: NukeCancelExecutionRequest,
) -> NukeCancelExecutionResultSuccess | NukeCancelExecutionResultFailure:
    """Cancel one loaded workflow's running execution because the engine exposes no execution ID."""
    attempted = "to cancel the running workflow"

    try:
        loaded = loaded_workflow.resolve(request.workflow_id)
    except AmbiguousWorkflowError:
        return failure(
            NukeCancelExecutionResultFailure, attempted=attempted, because=_ambiguous_because(), error=ValueError
        )
    if loaded is None:
        return failure(
            NukeCancelExecutionResultFailure,
            attempted=attempted,
            because="no workflow is loaded, so there is nothing to cancel.",
        )

    flow_name = await loaded_workflow.flow_name(loaded.open_id)
    if flow_name is None:
        return failure(
            NukeCancelExecutionResultFailure,
            attempted=attempted,
            because="the loaded workflow has no flow to cancel.",
        )

    cancelled = await flow_run.cancel(flow_name, loaded.open_id)
    if cancelled.value is None:
        return failure(
            NukeCancelExecutionResultFailure,
            attempted=attempted,
            because=f"the engine refused. {cancelled.details}",
        )

    return NukeCancelExecutionResultSuccess(result_details="Requested cancellation of the running workflow.")
