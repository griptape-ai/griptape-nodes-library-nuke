"""Host protocol names and compatibility rules."""

from __future__ import annotations

PROTOCOL_VERSION = 1

# Oldest first; negotiation selects the highest mutual version. A host that sends no
# client_protocol_versions at all is assumed to speak PROTOCOL_VERSION, not the newest member
# here, so bumping this tuple never changes what a silent (old) client is assumed to support.
# Version 2 adds multi-workflow support: workflow_id becomes a required selector on the verbs
# that act on a loaded workflow, instead of an optional guard against the one loaded workflow.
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
