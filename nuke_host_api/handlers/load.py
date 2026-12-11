"""Load and describe a workflow."""

from __future__ import annotations

from griptape_nodes.retained_mode.events.context_events import (
    CloseWorkflowRequest,
    CloseWorkflowResultSuccess,
    OpenWorkflowRequest,
    OpenWorkflowResultSuccess,
)
from griptape_nodes.retained_mode.events.workflow_events import (
    ImportWorkflowRequest,
    ImportWorkflowResultSuccess,
)

from nuke_host_api import engine, flow_run, loaded_workflow, parameter_values, run_outcome, shape
from nuke_host_api.dispatch import failure, verb
from nuke_host_api.events import (
    NukeLoadWorkflowRequest,
    NukeLoadWorkflowResultFailure,
    NukeLoadWorkflowResultSuccess,
)
from nuke_host_api.protocol import PARAMETER_SECTIONS


@verb(NukeLoadWorkflowRequest, bind_loaded_workflow=False)
async def handle_load_workflow(
    request: NukeLoadWorkflowRequest,
) -> NukeLoadWorkflowResultSuccess | NukeLoadWorkflowResultFailure:
    """Load a workflow, adding it to the host's loaded set. Loading one already loaded reloads it."""
    if request.workflow_id and request.file_path:
        return failure(
            NukeLoadWorkflowResultFailure,
            attempted="to load a workflow",
            because=(
                f"both workflow_id '{request.workflow_id}' and file_path '{request.file_path}' were given, "
                f"and they may name different workflows. Send one."
            ),
            error=ValueError,
        )
    if not request.workflow_id and not request.file_path:
        return failure(
            NukeLoadWorkflowResultFailure,
            attempted="to load a workflow",
            because="neither workflow_id nor file_path was given, so there is nothing to load.",
            error=ValueError,
        )

    return await _load(request)


async def _load(request: NukeLoadWorkflowRequest) -> NukeLoadWorkflowResultSuccess | NukeLoadWorkflowResultFailure:
    if request.file_path:
        imported = await engine.request(ImportWorkflowRequest(file_path=request.file_path), ImportWorkflowResultSuccess)
        if imported.value is None:
            return failure(
                NukeLoadWorkflowResultFailure,
                attempted=f"to load the workflow file '{request.file_path}'",
                because=f"the engine could not import it. {imported.details}",
            )
        workflow_id = imported.value.workflow_name
    else:
        workflow_id = request.workflow_id

    attempted = f"to load workflow '{workflow_id}'"

    # A workflow already in the host's loaded set is reloaded, not added again: the host's own
    # copy is closed first so it reopens from its file, which resets values and picks up changes
    # on disk. Any other loaded workflow is untouched; loading does not replace it. An editor
    # tab's copy of this same name is never closed. The reservation covers the whole reload,
    # including the registry lookup below, so a concurrent execute cannot start on the copy
    # being torn down.
    previous = loaded_workflow.current(workflow_id)
    if previous is not None and previous.opened_by_host and previous.name == workflow_id:
        with flow_run.reserve(previous.open_id) as reserved:
            if not reserved or await loaded_workflow.running(previous.open_id):
                return failure(
                    NukeLoadWorkflowResultFailure,
                    attempted=attempted,
                    because=(
                        f"'{workflow_id}' is already executing or loading, and reloading replaces the copy "
                        "in use. Wait for it to finish, or cancel a run with NukeCancelExecutionRequest, "
                        "then retry."
                    ),
                    workflow_id=workflow_id,
                )
            return await _open(workflow_id, attempted, previous)

    # Nothing of the host's is being replaced, so there is nothing to reserve against.
    return await _open(workflow_id, attempted, None)


async def _open(
    workflow_id: str, attempted: str, previous: loaded_workflow.LoadedWorkflow | None
) -> NukeLoadWorkflowResultSuccess | NukeLoadWorkflowResultFailure:
    # Checked first, so an unknown name never reaches the engine as an open.
    found = await engine.lookup_workflow(workflow_id)
    if not found.registry_readable:
        return failure(
            NukeLoadWorkflowResultFailure,
            attempted=attempted,
            because="the engine could not read the workflow registry.",
            workflow_id=workflow_id,
        )
    entry = found.entry
    if entry is None:
        return failure(
            NukeLoadWorkflowResultFailure,
            attempted=attempted,
            because="no workflow with that name is registered.",
            error=KeyError,
            workflow_id=workflow_id,
        )

    reloading = False
    if previous is not None:
        closed = await engine.request(CloseWorkflowRequest(workflow_id=previous.open_id), CloseWorkflowResultSuccess)
        if closed.value is None:
            return failure(
                NukeLoadWorkflowResultFailure,
                attempted=attempted,
                because=(
                    "the engine would not close the copy loaded before, so it could not reopen it from its "
                    f"file. {closed.details}"
                ),
                workflow_id=workflow_id,
            )
        loaded_workflow.forget(previous.open_id)
        run_outcome.clear(previous.open_id)
        reloading = True

    # Opened before any other workflow is closed, so a failed open leaves the host's previous
    # workflow loaded. A workflow already open in an editor tab comes back as it is.
    opened = await engine.request(OpenWorkflowRequest(workflow_name=workflow_id), OpenWorkflowResultSuccess)
    if opened.value is None:
        because = f"the engine could not open it. {opened.details}"
        if reloading:
            because = f"{because} The copy loaded before was closed to reopen it, so nothing is loaded now."
        return failure(
            NukeLoadWorkflowResultFailure,
            attempted=attempted,
            because=because,
            workflow_id=workflow_id,
            engine_state_cleared=reloading,
        )
    open_id = opened.value.open_workflow.workflow_id
    # already_open is True here only for an editor tab's copy: the host's own copy of this name,
    # if any, was just closed above, so a host reload always reopens as a fresh, host-owned open.
    opened_by_host = not opened.value.already_open

    loaded_workflow.record(open_id, workflow_id, opened_by_host=opened_by_host)
    run_outcome.clear(open_id)

    declared_shape = shape.with_saved_defaults(
        await loaded_workflow.declared_shape(open_id), shape.workflow_shape(entry)
    )
    with loaded_workflow.bound(open_id):
        input_values, output_values, unavailable = await parameter_values.read_sections(
            declared_shape, list(PARAMETER_SECTIONS)
        )

    return NukeLoadWorkflowResultSuccess(
        workflow_id=workflow_id,
        name=str(entry.get("name") or workflow_id),
        inputs=shape.declared_parameters(declared_shape.get("inputs")),
        outputs=shape.declared_parameters(declared_shape.get("outputs")),
        input_values=input_values,
        output_values=output_values,
        unavailable=unavailable,
        result_details=f"Loaded workflow '{workflow_id}' for a host client.",
    )
