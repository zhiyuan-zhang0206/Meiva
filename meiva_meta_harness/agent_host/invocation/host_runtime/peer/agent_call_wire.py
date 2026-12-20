from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import LiveTurnID
from base.api_contracts.harness.values import AgentRunStatus
from base.api_contracts.runtime_event import MAX_SEQ
from meiva_meta_harness.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias

AGENT_CALL = "agent.sdk.call"
# A call or spawn of the sending node itself, for a caller that is no Agent (an external MCP
# client). A node call names its target as the packet's `agent`, a node spawn its external spawner.
AGENT_CALL_NODE = "agent.sdk.call-node"
AGENT_CALL_REPLY = "agent.sdk.reply"
AGENT_SPAWN = "agent.sdk.spawn"
AGENT_SPAWN_NODE = "agent.sdk.spawn-node"
AGENT_SPAWN_REPLY = "agent.sdk.spawn.reply"

type Token = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Snapshot(_Wire):
    action: Literal["snapshot"] = "snapshot"


class ReadStatus(_Wire):
    action: Literal["read_status"] = "read_status"


class LastMessage(_Wire):
    action: Literal["last_message"] = "last_message"


class Interrupt(_Wire):
    action: Literal["interrupt"] = "interrupt"
    turn_id: LiveTurnID | None
    operation_key: Token
    message: Annotated[str, Field(min_length=1, max_length=64 * 1024, pattern=r"\S")] | None


class AgentCall(_Wire):
    target: UUID7
    nonce: Token
    operation: Annotated[
        Snapshot | ReadStatus | LastMessage | Interrupt, Field(discriminator="action")
    ]


class TurnSnapshot(_Wire):
    kind: Literal["snapshot"] = "snapshot"
    turn_id: LiveTurnID | None


class LastMessageResult(_Wire):
    kind: Literal["last_message"] = "last_message"
    text: str | None


class StatusResult(_Wire):
    kind: Literal["status"] = "status"
    status: AgentRunStatus


class InterruptResult(_Wire):
    kind: Literal["interrupt"] = "interrupt"
    interrupted: bool
    inbox_id: Annotated[int, Field(gt=0, le=MAX_SEQ)] | None


class AgentCallReply(_Wire):
    attempt: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    value: Annotated[
        TurnSnapshot | StatusResult | LastMessageResult | InterruptResult,
        Field(discriminator="kind"),
    ]


class RemoteSpawnCall(_Wire):
    nonce: Token
    parent_alias: LegacyAgentAlias | None = None
    prompt: Annotated[str, Field(min_length=1, max_length=16_384)] | None = None
    label: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    harness: Harness | None = None
    model: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
    reasoning_effort: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    display_to_user: bool = False


class RemoteSpawnReply(_Wire):
    attempt: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    agent: UUID7
    alias: LegacyAgentAlias
