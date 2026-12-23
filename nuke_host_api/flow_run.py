"""Start, reserve, and cancel the host's runs, one at a time per loaded workflow."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING

from griptape_nodes.retained_mode.events.execution_events import (
    CancelFlowRequest,
    CancelFlowResultSuccess,
    StartFlowRequest,
    StartFlowResultSuccess,
)

from nuke_host_api import engine, loaded_workflow, notify, run_outcome

if TYPE_CHECKING:
    from collections.abc import Iterator

    from nuke_host_api.loaded_workflow import LoadedWorkflow

logger = logging.getLogger("griptape_nodes")

_LOADING = False


@contextmanager
def loading() -> Iterator[bool]:
    """Hold for a whole load, so a second load is refused rather than racing it."""
    global _LOADING  # noqa: PLW0603
    if _LOADING:
        yield False
        return
    _LOADING = True
    try:
        yield True
    finally:
        _LOADING = False


@contextmanager
def reserve(*workflows: LoadedWorkflow) -> Iterator[bool]:
    """Reserve before the first await, so a racing execute or load of the same workflow is refused before it writes."""
    if any(pending(workflow) for workflow in workflows):
        yield False
        return
    for workflow in workflows:
        workflow.run.reserved = True
    try:
        yield True
    finally:
        for workflow in workflows:
            workflow.run.reserved = False


def start(flow_name: str, workflow: LoadedWorkflow, end_nodes: frozenset[str]) -> None:
    run_outcome.begin_host_run(workflow.outcome, end_nodes)
    workflow.run.task = asyncio.create_task(_run(flow_name, workflow))


async def cancel(flow_name: str, workflow: LoadedWorkflow) -> engine.Attempt[CancelFlowResultSuccess]:
    """Track every cancel because the start request can finish before cancellation is reported."""
    task = asyncio.create_task(engine.request(CancelFlowRequest(flow_name=flow_name), CancelFlowResultSuccess))
    workflow.run.cancels.add(task)
    task.add_done_callback(workflow.run.cancels.discard)
    return await task


def pending(workflow: LoadedWorkflow) -> bool:
    """True from reservation until the run's verdict is published."""
    task = workflow.run.task
    return workflow.run.reserved or (task is not None and not task.done())


async def busy(workflow: LoadedWorkflow) -> bool:
    return pending(workflow) or await loaded_workflow.running(workflow)


async def engine_busy() -> bool:
    """Whether anything is loading or running in any open workflow, for verbs that affect them all."""
    if _LOADING or any(pending(workflow) for workflow in loaded_workflow.all_loaded()):
        return True
    return await engine.any_workflow_running()


async def _run(flow_name: str, workflow: LoadedWorkflow) -> None:
    """Wait for pending cancels because their terminal events may follow the start response."""
    failure: str | None = f"the start request for flow '{flow_name}' ended without an answer."
    raised = False
    try:
        started = await engine.request(StartFlowRequest(flow_name=flow_name), StartFlowResultSuccess)
        failure = (
            None if started.value is not None else f"the engine reported flow '{flow_name}' failed. {started.details}"
        )
    except Exception as e:
        # Detached, so nothing would retrieve a re-raise; the verdict is the report.
        failure = f"the start request for flow '{flow_name}' raised: {e}"
        logger.exception("Nuke host API: %s", failure)
        raised = True
    finally:
        while workflow.run.cancels:
            await asyncio.wait(set(workflow.run.cancels))
        # A run left open would hold every later editor run's verdict.
        if failure is not None and not raised:
            logger.error("Nuke host API: %s", failure)
        notify.publish(run_outcome.conclude(workflow.outcome, failure, workflow.name))
