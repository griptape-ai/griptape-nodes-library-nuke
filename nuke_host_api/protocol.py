"""Host protocol names and compatibility rules."""

from __future__ import annotations

# Assumed for a host that offers no versions, so it must stay the oldest one a plugin shipped with.
PROTOCOL_VERSION = 1

# Loads add to the host's loaded workflows instead of replacing them.
MULTI_WORKFLOW_PROTOCOL_VERSION = 2

# Oldest first; negotiation selects the highest mutual version.
SUPPORTED_PROTOCOL_VERSIONS = (1, 2)


class Verb:
    """Wire request type names."""

    CONNECT = "NukeConnectRequest"
    DISCONNECT = "NukeDisconnectRequest"
    PING = "NukePingRequest"
    LIST_WORKFLOWS = "NukeListWorkflowsRequest"
    DESCRIBE_WORKFLOW = "NukeDescribeWorkflowRequest"
    LOAD_WORKFLOW = "NukeLoadWorkflowRequest"
    EXECUTE_WORKFLOW = "NukeExecuteWorkflowRequest"
    GET_EXECUTION_STATE = "NukeGetExecutionStateRequest"
    GET_PARAMETER_VALUES = "NukeGetParameterValuesRequest"
    SET_PARAMETER_VALUES = "NukeSetParameterValuesRequest"
    CANCEL_EXECUTION = "NukeCancelExecutionRequest"
    LIST_PROJECTS = "NukeListProjectsRequest"
    GET_CURRENT_PROJECT = "NukeGetCurrentProjectRequest"
    SET_CURRENT_PROJECT = "NukeSetCurrentProjectRequest"
    DESCRIBE_PROJECT = "NukeDescribeProjectRequest"


class Notification:
    NODE_STATE = "NukeNodeStateEvent"
    PARAMETER_VALUE = "NukeParameterValueEvent"
    EXECUTION_STATE = "NukeExecutionStateEvent"
    EXECUTION_NODES = "NukeExecutionNodesEvent"
    HOST_DISCONNECT = "NukeHostDisconnectEvent"


class DisconnectCause:
    """New causes are additive and do not require a protocol version bump."""

    CLAIM_TAKEN = "claim_taken"


DISCONNECT_CAUSES = (DisconnectCause.CLAIM_TAKEN,)


class NodeState:
    UNRESOLVED = "unresolved"
    RUNNING = "running"
    RESOLVED = "resolved"
    FAILED = "failed"


class ParameterSection:
    INPUTS = "inputs"
    OUTPUTS = "outputs"


PARAMETER_SECTIONS = (ParameterSection.INPUTS, ParameterSection.OUTPUTS)


class ExecutionState:
    """A run's single verdict."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ValueType:
    """``INT`` and ``FLOAT`` are separate members because Nuke's Int_Knob and Double_Knob are."""

    IMAGE = "GTImage"
    MOVIE = "GTMovie"
    FILE = "GTFile"
    TEXT = "GTText"
    INT = "GTInt"
    FLOAT = "GTFloat"
    BOOL = "GTBool"
    # A declared type this protocol has no knob for, so a host can mark the parameter unsupported.
    UNKNOWN = "GTUnknown"


VALUE_TYPES = (
    ValueType.IMAGE,
    ValueType.MOVIE,
    ValueType.FILE,
    ValueType.TEXT,
    ValueType.INT,
    ValueType.FLOAT,
    ValueType.BOOL,
    ValueType.UNKNOWN,
)
