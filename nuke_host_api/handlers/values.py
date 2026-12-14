"""Read and write values on a loaded workflow."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nuke_host_api import flow_run, loaded_workflow, parameter_values, shape
from nuke_host_api.dispatch import failure, workflow_verb
from nuke_host_api.events import (
    NukeGetParameterValuesRequest,
    NukeGetParameterValuesResultFailure,
    NukeGetParameterValuesResultSuccess,
    NukeSetParameterValuesRequest,
    NukeSetParameterValuesResultFailure,
    NukeSetParameterValuesResultSuccess,
)
from nuke_host_api.protocol import PARAMETER_SECTIONS

if TYPE_CHECKING:
    from nuke_host_api.loaded_workflow import LoadedWorkflow

_READ = "to read declared parameter values"
_WRITE = "to set parameter values on the loaded workflow"


@workflow_verb(NukeGetParameterValuesRequest, NukeGetParameterValuesResultFailure, lambda _: _READ)
async def handle_get_parameter_values(
    request: NukeGetParameterValuesRequest, loaded: LoadedWorkflow
) -> NukeGetParameterValuesResultSuccess | NukeGetParameterValuesResultFailure:
    # Deduplicate before validation so repeated names do not inflate the reported section count.
    sections: list[str] = list(dict.fromkeys(request.sections)) if request.sections else list(PARAMETER_SECTIONS)
    unknown = [section for section in sections if section not in PARAMETER_SECTIONS]
    if unknown:
        return failure(
            NukeGetParameterValuesResultFailure,
            attempted=_READ,
            because=f"section(s) {unknown} are not recognized. Use one or more of {list(PARAMETER_SECTIONS)}.",
            error=ValueError,
        )

    inputs, outputs, unavailable = await parameter_values.read_sections(
        await loaded_workflow.declared_shape(loaded), sections
    )

    return NukeGetParameterValuesResultSuccess(
        workflow_id=loaded.name,
        requested_sections=sections,
        inputs=inputs,
        outputs=outputs,
        unavailable=unavailable,
        result_details=f"Read {len(sections)} section(s) of parameter values for '{loaded.name}'.",
    )


@workflow_verb(NukeSetParameterValuesRequest, NukeSetParameterValuesResultFailure, lambda _: _WRITE)
async def handle_set_parameter_values(
    request: NukeSetParameterValuesRequest, loaded: LoadedWorkflow
) -> NukeSetParameterValuesResultSuccess | NukeSetParameterValuesResultFailure:
    """Refuse writes during execution because parameter-read timing is unavailable."""
    if parameter_values.carries_no_values(request.inputs):
        return failure(
            NukeSetParameterValuesResultFailure,
            attempted=_WRITE,
            because="no values were given, so there is nothing to set.",
            error=ValueError,
            workflow_id=loaded.name,
        )

    if await flow_run.busy(loaded):
        return failure(
            NukeSetParameterValuesResultFailure,
            attempted=_WRITE,
            because=(
                f"'{loaded.name}' is already executing or loading, and a value set mid-run cannot be told apart "
                "from one that arrives in time for the node that reads it or one that arrives too late. Wait for "
                "the current run to finish, or cancel it with NukeCancelExecutionRequest, then retry."
            ),
            workflow_id=loaded.name,
        )

    declared = shape.input_parameter_types(await loaded_workflow.declared_shape(loaded))

    refusal = parameter_values.unaddressable_inputs_reason(loaded.name, declared)
    if refusal is not None:
        return failure(
            NukeSetParameterValuesResultFailure,
            attempted=_WRITE,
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
