"""Read and write values on a loaded workflow."""

from __future__ import annotations

from nuke_host_api import flow_run, loaded_workflow, parameter_values, shape
from nuke_host_api.dispatch import failure, verb
from nuke_host_api.events import (
    NukeGetParameterValuesRequest,
    NukeGetParameterValuesResultFailure,
    NukeGetParameterValuesResultSuccess,
    NukeSetParameterValuesRequest,
    NukeSetParameterValuesResultFailure,
    NukeSetParameterValuesResultSuccess,
)
from nuke_host_api.loaded_workflow import AmbiguousWorkflowError
from nuke_host_api.protocol import PARAMETER_SECTIONS

_AMBIGUOUS_BECAUSE = "more than one workflow is loaded; name one with workflow_id."


@verb(NukeGetParameterValuesRequest)
async def handle_get_parameter_values(
    request: NukeGetParameterValuesRequest,
) -> NukeGetParameterValuesResultSuccess | NukeGetParameterValuesResultFailure:
    attempted = "to read declared parameter values"

    # Deduplicate before validation so repeated names do not inflate the reported section count.
    sections: list[str] = list(dict.fromkeys(request.sections)) if request.sections else list(PARAMETER_SECTIONS)
    unknown = [section for section in sections if section not in PARAMETER_SECTIONS]
    if unknown:
        return failure(
            NukeGetParameterValuesResultFailure,
            attempted=attempted,
            because=f"section(s) {unknown} are not recognized. Use one or more of {list(PARAMETER_SECTIONS)}.",
            error=ValueError,
        )

    try:
        loaded = loaded_workflow.resolve(request.workflow_id)
    except AmbiguousWorkflowError:
        return failure(
            NukeGetParameterValuesResultFailure, attempted=attempted, because=_AMBIGUOUS_BECAUSE, error=ValueError
        )
    if loaded is None:
        return failure(
            NukeGetParameterValuesResultFailure,
            attempted=attempted,
            because="no workflow is loaded, so there are no parameters to read. Load one with NukeLoadWorkflowRequest.",
        )

    inputs, outputs, unavailable = await parameter_values.read_sections(
        await loaded_workflow.declared_shape(loaded.open_id), sections
    )

    return NukeGetParameterValuesResultSuccess(
        workflow_id=loaded.name,
        requested_sections=sections,
        inputs=inputs,
        outputs=outputs,
        unavailable=unavailable,
        result_details=f"Read {len(sections)} section(s) of parameter values for '{loaded.name}'.",
    )


@verb(NukeSetParameterValuesRequest)
async def handle_set_parameter_values(
    request: NukeSetParameterValuesRequest,
) -> NukeSetParameterValuesResultSuccess | NukeSetParameterValuesResultFailure:
    """Refuse writes during execution because parameter-read timing is unavailable."""
    attempted = "to set parameter values on the loaded workflow"

    try:
        loaded = loaded_workflow.resolve(request.workflow_id)
    except AmbiguousWorkflowError:
        return failure(
            NukeSetParameterValuesResultFailure, attempted=attempted, because=_AMBIGUOUS_BECAUSE, error=ValueError
        )

    if parameter_values.carries_no_values(request.inputs):
        return failure(
            NukeSetParameterValuesResultFailure,
            attempted=attempted,
            because="no values were given, so there is nothing to set.",
            error=ValueError,
            workflow_id=loaded.name if loaded is not None else request.workflow_id,
        )

    if loaded is None:
        return failure(
            NukeSetParameterValuesResultFailure,
            attempted=attempted,
            because="no workflow is loaded, so there is nothing to set values on. Load one with NukeLoadWorkflowRequest.",
        )

    if await flow_run.busy(loaded.open_id):
        return failure(
            NukeSetParameterValuesResultFailure,
            attempted=attempted,
            because=(
                f"'{loaded.name}' is already executing or loading, and a value set mid-run cannot be told apart from one that "
                "arrives in time for the node that reads it or one that arrives too late. Wait for the current "
                "run to finish, or cancel it with NukeCancelExecutionRequest, then retry."
            ),
            workflow_id=loaded.name,
        )

    declared = shape.input_parameter_types(await loaded_workflow.declared_shape(loaded.open_id))

    refusal = parameter_values.unaddressable_inputs_reason(loaded.name, declared)
    if refusal is not None:
        return failure(
            NukeSetParameterValuesResultFailure,
            attempted=attempted,
            because=refusal.because,
            error=refusal.error,
            workflow_id=loaded.name,
        )

    applied, rejected = await parameter_values.apply_inputs(request.inputs, declared)

    return NukeSetParameterValuesResultSuccess(
        workflow_id=loaded.name,
        applied_inputs=applied,
        rejected_inputs=rejected,
        result_details=f"Set {len(applied)} value(s) on '{loaded.name}', rejected {len(rejected)}.",
    )
