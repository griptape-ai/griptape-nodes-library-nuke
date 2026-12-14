"""Load and describe a workflow."""

from __future__ import annotations

import logging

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

from nuke_host_api import engine, flow_run, host_claim, loaded_workflow, parameter_values, shape
from nuke_host_api.dispatch import failure, verb
from nuke_host_api.events import (
    NukeLoadWorkflowRequest,
    NukeLoadWorkflowResultFailure,
    NukeLoadWorkflowResultSuccess,
)
from nuke_host_api.protocol import MULTI_WORKFLOW_PROTOCOL_VERSION, PARAMETER_SECTIONS

logger = logging.getLogger("griptape_nodes")


@verb(NukeLoadWorkflowRequest, bind_loaded_workflow=False)
async def handle_load_workflow(
    request: NukeLoadWorkflowRequest,
) -> NukeLoadWorkflowResultSuccess | NukeLoadWorkflowResultFailure:
    """Validate before loading because a load replaces a workflow the host's verbs act on."""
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

    # Held for the whole load, so a second load is refused rather than racing this one.
    with flow_run.loading() as free:
        if not free:
            return failure(
                NukeLoadWorkflowResultFailure,
                attempted=f"to load '{request.workflow_id or request.file_path}'",
                because="another load is in progress. Wait for it to finish, then retry.",
                workflow_id=request.workflow_id,
            )
        return await _import_and_load(request)


async def _import_and_load(
    request: NukeLoadWorkflowRequest,
) -> NukeLoadWorkflowResultSuccess | NukeLoadWorkflowResultFailure:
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
    replaced = _replaced_by(workflow_id)

    # Reserved for the rest of the load, so an execute cannot start on a graph being torn down.
    with flow_run.reserve(*replaced) as reserved:
        busy = [previous.name for previous in replaced if await loaded_workflow.running(previous)]
        if not reserved or busy:
            return failure(
                NukeLoadWorkflowResultFailure,
                attempted=attempted,
                because=(
                    "a workflow this load replaces is executing or loading. "
                    "Wait for it to finish, or cancel a run with NukeCancelExecutionRequest, then retry."
                ),
                workflow_id=request.workflow_id,
            )
        return await _load(workflow_id, attempted, replaced)


def _replaced_by(workflow_id: str) -> list[loaded_workflow.LoadedWorkflow]:
    """A version 1 load replaces whatever the host loaded; a multi-workflow load replaces only its own name."""
    loaded = loaded_workflow.all_loaded()
    if host_claim.negotiated_version() >= MULTI_WORKFLOW_PROTOCOL_VERSION:
        return [entry for entry in loaded if entry.name == workflow_id]
    return loaded


async def _load(
    workflow_id: str, attempted: str, replaced: list[loaded_workflow.LoadedWorkflow]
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

    # The host's own copy is closed first so it reopens from its file, which resets values and picks
    # up changes on disk. An editor tab's copy is never closed.
    reloaded = next((p for p in replaced if p.opened_by_host and p.name == workflow_id), None)
    if reloaded is not None:
        closed = await engine.request(CloseWorkflowRequest(workflow_id=reloaded.open_id), CloseWorkflowResultSuccess)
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
        loaded_workflow.forget(reloaded.open_id)

    # Opened before any other workflow is closed, so a failed open leaves the host's previous
    # workflow loaded. A workflow already open in an editor tab comes back as it is.
    opened = await engine.request(OpenWorkflowRequest(workflow_name=workflow_id), OpenWorkflowResultSuccess)
    if opened.value is None:
        because = f"the engine could not open it. {opened.details}"
        if reloaded is not None:
            gone = "nothing is loaded now" if not loaded_workflow.all_loaded() else "it is not loaded now"
            because = f"{because} The copy loaded before was closed to reopen it, so {gone}."
        return failure(
            NukeLoadWorkflowResultFailure,
            attempted=attempted,
            because=because,
            workflow_id=workflow_id,
            engine_state_cleared=reloaded is not None,
        )
    open_id = opened.value.open_workflow.workflow_id
    opened_by_host = not opened.value.already_open

    left_open: list[str] = []
    for previous in replaced:
        if previous is reloaded:
            continue
        if previous.open_id == open_id:
            # An editor tab's copy loaded again stays the editor's.
            opened_by_host = previous.opened_by_host
            continue
        if previous.opened_by_host:
            reason = await _close_previous(previous)
            if reason is not None:
                left_open.append(reason)
        loaded_workflow.forget(previous.open_id)

    # A fresh record, so the previous graph's run state and verdict go with the old one.
    loaded = loaded_workflow.record(open_id, workflow_id, opened_by_host=opened_by_host)

    declared_shape = shape.with_saved_defaults(
        await loaded_workflow.declared_shape(loaded), shape.workflow_shape(entry)
    )
    with loaded_workflow.bound(loaded):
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
        result_details=" ".join([f"Loaded workflow '{workflow_id}' for a host client.", *left_open]),
    )


async def _close_previous(previous: loaded_workflow.LoadedWorkflow) -> str | None:
    """Close a workflow the host opened for an earlier load, returning why it stayed open, if it did."""
    closed = await engine.request(CloseWorkflowRequest(workflow_id=previous.open_id), CloseWorkflowResultSuccess)
    if closed.value is not None:
        return None
    left_open = f"Could not close '{previous.name}', which Nuke opened for its previous load, so it is still open: {closed.details}"
    logger.warning("Nuke host API: %s", left_open)
    return left_open
