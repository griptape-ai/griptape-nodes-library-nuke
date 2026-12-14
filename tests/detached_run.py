from __future__ import annotations

from nuke_host_api import loaded_workflow


async def settled() -> None:
    """Await the runs execute detached, so assertions see their outcome."""
    for workflow in list(loaded_workflow._LOADED.values()):
        task = workflow.run.task
        if task is not None and not task.done():
            await task
