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
    LiveGeneration as Generation,
)
from base.api_contracts.live_chat import (
    LiveNodeID as NodeID,
)
from base.api_contracts.runtime_event import ConfirmedSeq, LegacyAgentAlias
from base.cluster.authority.peer_contract.trust import canonical_json

OPERATOR_PEER_PATH = "/host-local/operator-peer"
OPERATOR_DIRECTORY_PATH = "/host-local/operator-peer-directory"
OPERATOR_ROSTER_PATH = "/host-local/operator-peer-roster"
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
    "PeerAgentRow",
    "PeerAgentsReply",
    "PeerDirectoryReply",
    "PeerDirectoryRequest",
    "PeerHostedAgent",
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
    generation: Generation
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


class PeerDirectoryRequest(_Wire):
    ingress: NodeID
    focus: RosterFocus | None = Field(default=None, exclude_if=_no_focus)


class PeerHostedAgent(_Wire):
    agent: UUID7
    generation: Generation


class PeerDirectoryReply(_Wire):
    node: NodeID
    agents: tuple[PeerHostedAgent, ...]


# meiva:note
# One row of a peer's operator roster (`meiva agents ls`): every Agent it runs, hidden workers
# and External MCP Agents included. The live roster (`PeerRosterReply`) cannot carry these: it
# lists only Agents shown in Chat and computes full activity for each, while `ls` needs every
# Agent's identity and no activity. Its fields carry the `/host-local/roster` row's own types (the
# alias is the roster's integer number), so a row passes through unconverted.
class PeerAgentRow(_Wire):
    agent: UUID7
    generation: Generation
    harness: Annotated[str, Field(min_length=1, max_length=64)]
    node: Annotated[str, Field(min_length=1, max_length=128)]
    display_to_user: bool
    alias: LegacyAgentAlias | None = None
    label: str | None = None


class PeerAgentsReply(_Wire):
    node: NodeID
    agents: tuple[PeerAgentRow, ...]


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
