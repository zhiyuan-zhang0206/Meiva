from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field, JsonValue

from base.api_contracts.live_chat import (
    ActiveSchedule,
    ChatViewAction,
    LiveHostModel,
    LiveOperations,
    LiveOperatorAgent,
    LiveShell,
    LiveSubagent,
    WorkerObservation,
)
from base.api_contracts.live_chat import (
    LiveGeneration as Generation,
)
from base.api_contracts.live_chat import (
    LiveNodeID as NodeID,
)
from base.cluster.authority.peer_contract.trust import canonical_json

OPERATOR_PEER_PATH = "/host-local/operator-peer"
OPERATOR_DIRECTORY_PATH = "/host-local/operator-peer-directory"
OPERATOR_ROSTER_PATH = "/host-local/operator-peer-roster"
MAX_OPERATOR_REQUEST = 64 << 10
MAX_OPERATOR_REPLY = 8 << 20

type OperatorAction = (
    Literal[
        "timeline",
        "send",
        "cancel",
        "workspace_document",
        "workspace_files",
        "attachment",
        "questions",
        "answer_questions",
        "steps",
        "activity",
        "commands",
    ]
    | ChatViewAction
)

__all__ = [
    "MAX_OPERATOR_REPLY",
    "MAX_OPERATOR_REQUEST",
    "OPERATOR_DIRECTORY_PATH",
    "OPERATOR_PEER_PATH",
    "OPERATOR_ROSTER_PATH",
    "ActiveSchedule",
    "Digest",
    "Generation",
    "LiveHostModel",
    "LiveOperations",
    "LiveOperatorAgent",
    "LiveShell",
    "LiveSubagent",
    "NodeID",
    "OperatorAction",
    "OperatorReply",
    "PeerDirectoryReply",
    "PeerDirectoryRequest",
    "PeerHostedAgent",
    "PeerOperatorRequest",
    "PeerRosterReply",
    "ReplyStatus",
    "ScopedOperatorCall",
    "WorkerObservation",
    "live_operations",
]

type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type ReplyStatus = Literal[200, 400, 404, 409, 503]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class PeerOperatorRequest(_Wire):
    """One operator call from the node that serves the frontend to the node that hosts the Agent."""

    ingress: NodeID
    agent: UUID7
    generation: Generation
    action: OperatorAction
    values: dict[str, JsonValue]


class OperatorReply(_Wire):
    status: ReplyStatus
    values: dict[str, JsonValue]


class PeerDirectoryRequest(_Wire):
    ingress: NodeID


class PeerHostedAgent(_Wire):
    agent: UUID7
    generation: Generation


class PeerDirectoryReply(_Wire):
    node: NodeID
    agents: tuple[PeerHostedAgent, ...]


class PeerRosterReply(_Wire):
    node: NodeID
    agents: tuple[LiveOperatorAgent, ...]


class ScopedOperatorCall(_Wire):
    action: OperatorAction
    agent: UUID7
    generation: Generation
    values: dict[str, JsonValue]


def live_operations() -> LiveOperations:
    """A cluster member may do everything an operator can do; the cluster token is the gate."""
    return LiveOperations(
        submit=True,
        stop=True,
        set_chat_visibility=True,
        advance_chat_seen=True,
        mark_chat_unread=True,
        clear_chat_unread=True,
        workspace_files=True,
        attachments=True,
        activity=True,
    )
