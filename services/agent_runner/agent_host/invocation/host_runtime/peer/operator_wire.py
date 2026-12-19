from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, Field, JsonValue, model_validator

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
    LiveNodeID as NodeID,
)
from base.api_contracts.runtime_event import ConfirmedSeq
from base.cluster.authority.peer_contract.trust import canonical_json

OPERATOR_PEER_PATH = "/host-local/operator-peer"
OPERATOR_DIRECTORY_PATH = "/host-local/operator-peer-directory"
OPERATOR_ROSTER_PATH = "/host-local/operator-peer-roster"
OPERATOR_LINEAGE_PATH = "/host-local/operator-peer-lineage"
OPERATOR_AGENTS_PATH = "/host-local/operator-peer-agents"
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
        "reconcile",
        "settle",
        "configure",
        "activity",
        "commands",
        "label",
    ]
    | ChatViewAction
)

__all__ = [
    "MAX_OPERATOR_REPLY",
    "MAX_OPERATOR_REQUEST",
    "OPERATOR_AGENTS_PATH",
    "OPERATOR_DIRECTORY_PATH",
    "OPERATOR_LINEAGE_PATH",
    "OPERATOR_PEER_PATH",
    "OPERATOR_ROSTER_PATH",
    "ActiveSchedule",
    "Digest",
    "LiveHostModel",
    "LiveOperations",
    "LiveOperatorAgent",
    "LiveShell",
    "LiveSubagent",
    "NodeID",
    "OperatorAction",
    "OperatorReply",
    "PeerAgentsReply",
    "PeerDirectoryReply",
    "PeerDirectoryRequest",
    "PeerHostedAgent",
    "PeerLineageReply",
    "PeerLineageRequest",
    "PeerOperatorRequest",
    "PeerRosterReply",
    "ReplyStatus",
    "RosterFocus",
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
    action: OperatorAction
    values: dict[str, JsonValue]


class OperatorReply(_Wire):
    status: ReplyStatus
    values: dict[str, JsonValue]


class RosterFocus(_Wire):
    """The one Agent the operator opened, by UUID or alias: listed even when it is a hidden worker."""

    agent: UUID7 | None = None
    alias: ConfirmedSeq | None = None

    @model_validator(mode="after")
    def one_identity(self) -> Self:
        if (self.agent is None) == (self.alias is None):
            raise ValueError("a roster focus names exactly one of agent or alias")
        return self

    def matches(self, agent: UUID, alias: str | int | None) -> bool:
        return agent == self.agent or (alias is not None and str(alias) == self.alias)


def _no_focus(value: RosterFocus | None) -> bool:
    return value is None


class _PeerRosterRequest(_Wire):
    ingress: NodeID


class PeerDirectoryRequest(_PeerRosterRequest):
    focus: RosterFocus | None = Field(default=None, exclude_if=_no_focus)


class PeerHostedAgent(_Wire):
    agent: UUID7


class PeerDirectoryReply(_Wire):
    node: NodeID
    agents: tuple[PeerHostedAgent, ...]


# A peer's operator roster rows for `meiva agents ls` (`RosterAgent`, the roster's own row): every
# Agent it runs, hidden workers and External MCP Agents included. The live roster
# (`PeerRosterReply`) cannot carry these: it lists only Agents shown in Chat and computes full
# activity for each, while `ls` needs every Agent's identity and no activity.
class PeerAgentsReply[Row](_Wire):
    node: NodeID
    agents: tuple[Row, ...]


class PeerRosterReply[Row](_Wire):
    node: NodeID
    agents: tuple[Row, ...]


class PeerLineageRequest(_PeerRosterRequest):
    agents: tuple[UUID7, ...]


class PeerLineageReply(_Wire):
    parents: dict[UUID7, UUID7]


class ScopedOperatorCall(_Wire):
    action: OperatorAction
    agent: UUID7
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
