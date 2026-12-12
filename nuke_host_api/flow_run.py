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

logger = logging.getLogger("griptape_nodes")

# Every piece of per-run state here is keyed by the loaded workflow's open_id, so two different
# loaded workflows can each have their own reservation, task, and in-flight cancels. A second run
# of the *same* open_id while one is pending is still refused -- that guard's intent is correct;
# only its scope (session-wide -> per-workflow) changed.
_RUN: dict[str, asyncio.Task[None]] = {}
_RESERVED: set[str] = set()
_CANCELS: dict[str, set[asyncio.Task[engine.Attempt[CancelFlowResultSuccess]]]] = {}


@contextmanager
def reserve(open_id: str) -> Iterator[bool]:
    """Reserve before execute's first await so a racing execute on the same workflow is refused before writing inputs."""
    if pending(open_id):
        yield False
        return
    _RESERVED.add(open_id)
    try:
        yield True
    finally:
        _RESERVED.discard(open_id)


def start(flow_name: str, open_id: str, workflow_id: str, end_nodes: frozenset[str]) -> None:
    run_outcome.begin_host_run(open_id, end_nodes)
    _RUN[open_id] = asyncio.create_task(_run(flow_name, open_id, workflow_id))


async def cancel(flow_name: str, open_id: str) -> engine.Attempt[CancelFlowResultSuccess]:
    """Track every cancel because the start request can finish before cancellation is reported."""
    task = asyncio.create_task(engine.request(CancelFlowRequest(flow_name=flow_name), CancelFlowResultSuccess))
    _CANCELS.setdefault(open_id, set()).add(task)
    task.add_done_callback(lambda done: _CANCELS.get(open_id, set()).discard(done))
    return await task


def pending(open_id: str) -> bool:
    """True from reservation until that workflow's run verdict is published."""
    run = _RUN.get(open_id)
    return open_id in _RESERVED or (run is not None and not run.done())


async def busy(open_id: str) -> bool:
    return pending(open_id) or await loaded_workflow.running(open_id)


async def engine_busy() -> bool:
    """Like `busy`, but counting every open workflow's run, for verbs that affect them all."""
    any_pending = bool(_RESERVED) or any(not run.done() for run in _RUN.values())
    return any_pending or await engine.any_workflow_running()


async def _run(flow_name: str, open_id: str, workflow_id: str) -> None:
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
        cancels = _CANCELS.get(open_id)
        while cancels:
            await asyncio.wait(set(cancels))
        # A run left open would hold every later editor run's verdict.
        if failure is not None and not raised:
            logger.error("Nuke host API: %s", failure)
        notify.publish(run_outcome.conclude(open_id, failure, workflow_id))
