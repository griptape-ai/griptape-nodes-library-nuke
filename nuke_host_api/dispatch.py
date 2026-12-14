"""Guard handler request types and standardize failure results."""

from __future__ import annotations

import dataclasses
import functools
from typing import TYPE_CHECKING, Any

from griptape_nodes.retained_mode.events.base_events import (
    RequestPayload,
    ResultPayload,
    ResultPayloadFailure,
)

from nuke_host_api import loaded_workflow

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from nuke_host_api.loaded_workflow import LoadedWorkflow


def verb[R: RequestPayload](
    expected: type[R],
    *,
    bind_loaded_workflow: bool = True,
) -> Callable[[Callable[[R], Awaitable[ResultPayload]]], Callable[[RequestPayload], Awaitable[ResultPayload]]]:
    """Reject routing-table type mismatches before entering a handler.

    Handlers are async so the engine awaits them on its own loop. A sync handler would be
    driven on a side loop with the engine's loop blocked, starving event publication for as
    long as the handler runs.

    Handlers run bound to the host's one loaded workflow, if there is one, so their engine requests
    name it. Load opts out because it closes that workflow partway through.
    """

    def decorate(
        handler: Callable[[R], Awaitable[ResultPayload]],
    ) -> Callable[[RequestPayload], Awaitable[ResultPayload]]:
        @functools.wraps(handler)
        async def guarded(request: RequestPayload) -> ResultPayload:
            if not isinstance(request, expected):
                msg = f"Expected {expected.__name__}, got {type(request).__name__}"
                raise TypeError(msg)
            if not bind_loaded_workflow:
                return await handler(request)
            with loaded_workflow.bound():
                return await handler(request)

        return guarded

    return decorate


def workflow_verb[R: RequestPayload](
    expected: type[R],
    refusal: type[ResultPayloadFailure],
    attempted: Callable[[R], str],
) -> Callable[
    [Callable[[R, LoadedWorkflow], Awaitable[ResultPayload]]], Callable[[RequestPayload], Awaitable[ResultPayload]]
]:
    """A verb that acts on one loaded workflow: the one its ``workflow_id`` names, or the one loaded workflow.

    The workflow is resolved and bound once here and handed to the handler, so the handler acts on
    exactly the workflow its engine requests name. A request naming no loaded workflow, or none
    while several are loaded, gets ``refusal`` without reaching the handler.
    """

    def decorate(
        handler: Callable[[R, LoadedWorkflow], Awaitable[ResultPayload]],
    ) -> Callable[[RequestPayload], Awaitable[ResultPayload]]:
        @functools.wraps(handler)
        async def resolved(request: R) -> ResultPayload:
            workflow_id = str(getattr(request, "workflow_id", "") or "")
            echoed = _echoed_workflow_id(refusal, workflow_id)
            try:
                loaded = loaded_workflow.resolve(workflow_id)
            except loaded_workflow.AmbiguousWorkflowError as e:
                return failure(refusal, attempted=attempted(request), because=str(e), error=ValueError, **echoed)
            if loaded is None:
                return failure(
                    refusal,
                    attempted=attempted(request),
                    because=loaded_workflow.not_loaded_reason(workflow_id),
                    **echoed,
                )
            with loaded_workflow.bound(loaded):
                return await handler(request, loaded)

        return verb(expected, bind_loaded_workflow=False)(resolved)

    return decorate


def failure[F: ResultPayloadFailure](
    kind: type[F],
    *,
    attempted: str,
    because: str,
    error: type[Exception] = RuntimeError,
    **fields: Any,
) -> F:
    """Use the same failure text for result details and the exception message."""
    details = f"Attempted {attempted}. Failed because {because}"
    return kind(exception=error(details), result_details=details, **fields)


def _echoed_workflow_id(refusal: type[ResultPayloadFailure], workflow_id: str) -> dict[str, Any]:
    """Refusals that report a workflow say which one the request named."""
    if "workflow_id" in {field.name for field in dataclasses.fields(refusal)}:
        return {"workflow_id": workflow_id}
    return {}
