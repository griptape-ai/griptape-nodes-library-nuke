from __future__ import annotations

import logging
import time

from nuke_host_api import execution_bridge, flow_run, host_claim, library_version, loaded_workflow, notify
from nuke_host_api.dispatch import failure, verb
from nuke_host_api.engine import (
    engine_id,
    engine_name,
    engine_version,
    event_topic,
    join_session_as_host,
    leave_session_as_host,
    session_id,
)
from nuke_host_api.events import (
    NukeConnectRequest,
    NukeConnectResultFailure,
    NukeConnectResultSuccess,
    NukeDisconnectRequest,
    NukeDisconnectResultFailure,
    NukeDisconnectResultSuccess,
    NukeHostDisconnectEvent,
    NukePingRequest,
    NukePingResultSuccess,
)
from nuke_host_api.protocol import (
    PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    VALUE_TYPES,
    DisconnectCause,
)

logger = logging.getLogger("griptape_nodes")


def _local_time(epoch_seconds: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch_seconds))


@verb(NukeConnectRequest)
async def handle_connect(request: NukeConnectRequest) -> NukeConnectResultSuccess | NukeConnectResultFailure:
    offered = request.client_protocol_versions or [PROTOCOL_VERSION]
    mutual = sorted(set(offered) & set(SUPPORTED_PROTOCOL_VERSIONS), reverse=True)

    if not mutual:
        return failure(
            NukeConnectResultFailure,
            attempted=f"to connect a host speaking protocol version(s) {offered}",
            because=(
                f"this library supports {list(SUPPORTED_PROTOCOL_VERSIONS)}. "
                f"Update the host plugin, or install a library version that still supports it."
            ),
            error=ValueError,
            supported_protocol_versions=list(SUPPORTED_PROTOCOL_VERSIONS),
        )

    client = host_claim.canonical_name(request.client_name)
    if not client:
        return failure(
            NukeConnectResultFailure,
            attempted="to connect a host that sent no client_name",
            because=(
                "the host claim is keyed on the name, and two unnamed hosts cannot be told apart. "
                "Send a client_name that differs per session, such as the script name and user."
            ),
            error=ValueError,
            supported_protocol_versions=list(SUPPORTED_PROTOCOL_VERSIONS),
        )

    attempt = host_claim.claim(client, force=request.force)

    if not attempt.granted:
        running = await flow_run.engine_busy()
        try:
            workflow_id = loaded_workflow.workflow_id()
        except loaded_workflow.AmbiguousWorkflowError:
            # More than one workflow is loaded; naming one here would be arbitrary.
            workflow_id = ""
        activity = f"A workflow{f' ({workflow_id})' if workflow_id else ''} is running now. " if running else ""
        return failure(
            NukeConnectResultFailure,
            attempted=f"to connect {client}",
            because=(
                f"{attempt.holder.client_name} connected to this engine at "
                f"{_local_time(attempt.holder.connected_at)} and is the host it reports. {activity}"
                f"Send force=true to become that host instead. The other host is not disconnected, "
                f"keeps its own event subscription, and can still drive this engine."
            ),
            supported_protocol_versions=list(SUPPORTED_PROTOCOL_VERSIONS),
            host_client_name=attempt.holder.client_name,
            host_connected_at=attempt.holder.connected_at,
            running=running,
            workflow_id=workflow_id,
        )

    if attempt.displaced:
        logger.warning("Nuke host API: %s took the host claim from %s", client, attempt.displaced)
        # The transport cannot close another host's socket, so the displaced host is asked to.
        notify.publish(
            NukeHostDisconnectEvent(
                client_name=attempt.displaced,
                cause=DisconnectCause.CLAIM_TAKEN,
                reason=(
                    f"{client} connected with force and is the host this engine now reports. "
                    f"Disconnect, and connect again with force to take it back."
                ),
                replaced_by=client,
            )
        )

    # Engine discovery lists the session's clients, so the host joins the active session under
    # its claim name. Neither step can fail the handshake: a host that cannot be listed can
    # still drive the engine, as it always could.
    if attempt.displaced:
        await leave_session_as_host(attempt.displaced)
    await join_session_as_host(client)

    # The bridge is engine-global, so defer its cost until a host needs notifications.
    execution_bridge.ensure_installed()

    return NukeConnectResultSuccess(
        protocol_version=mutual[0],
        supported_protocol_versions=list(SUPPORTED_PROTOCOL_VERSIONS),
        engine_version=await engine_version(),
        library_version=library_version.version(),
        event_topic=event_topic(),
        value_types=list(VALUE_TYPES),
        engine_id=engine_id(),
        session_id=session_id(),
        engine_name=await engine_name(),
        host_client_name=attempt.holder.client_name,
        host_connected_at=attempt.holder.connected_at,
        displaced_client_name=attempt.displaced,
        result_details=f"Connected {client} on host API protocol version {mutual[0]}.",
    )


@verb(NukeDisconnectRequest)
async def handle_disconnect(
    request: NukeDisconnectRequest,
) -> NukeDisconnectResultSuccess | NukeDisconnectResultFailure:
    client = host_claim.canonical_name(request.client_name)
    if not client:
        return failure(
            NukeDisconnectResultFailure,
            attempted="to disconnect a host that sent no client_name",
            because="the host claim is keyed on the name. Send the client_name this host connected with.",
            error=ValueError,
        )

    released = host_claim.release_if_held_by(client)
    holder = host_claim.held()
    if released:
        # Discovery lists the host by its claim name, so a clean disconnect delists it too.
        await leave_session_as_host(client)
        details = f"Released the host claim held by {client}."
    elif holder is None:
        details = f"{client} held no claim, and no host holds one."
    else:
        details = f"{client} held no claim. {holder.client_name} holds it and keeps it."

    return NukeDisconnectResultSuccess(
        released=released,
        host_client_name=holder.client_name if holder else "",
        result_details=details,
    )


@verb(NukePingRequest)
async def handle_ping(_request: NukePingRequest) -> NukePingResultSuccess:
    return NukePingResultSuccess(result_details="Engine is alive.")
