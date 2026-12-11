from __future__ import annotations

import asyncio

from nuke_host_api import flow_run


async def settled() -> None:
    """Await every workflow's run execute detached, so assertions see its outcome."""
    tasks = list(flow_run._RUN.values())
    if tasks:
        await asyncio.gather(*tasks)
