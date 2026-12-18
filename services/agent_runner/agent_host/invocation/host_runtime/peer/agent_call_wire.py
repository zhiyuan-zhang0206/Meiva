from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field

from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias

AGENT_CALL = "agent.sdk.call"
# A call or spawn of the sending node itself, for a caller that is no Agent (an external MCP
# client). A node call names its target as the packet's `agent`, a node spawn its external spawner.
AGENT_CALL_NODE = "agent.sdk.call-node"
AGENT_CALL_REPLY = "agent.sdk.reply"
AGENT_SPAWN = "agent.sdk.spawn"
AGENT_SPAWN_NODE = "agent.sdk.spawn-node"
AGENT_SPAWN_REPLY = "agent.sdk.spawn.reply"

type InboxID = Annotated[int, Field(gt=0, le=MAX_SEQ)]
# The legacy placement generation. A receiver accepts it absent or 0 and refuses any other value
# with `unsupported_generation` (`require_generation_zero`); a sender still sends 0, because an
# older receiver requires the field.
type Generation = Annotated[int, Field(ge=0, le=MAX_SEQ)]
type Token = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Snapshot(_Wire):
    action: Literal["snapshot"] = "snapshot"


class LastMessage(_Wire):
    action: Literal["last_message"] = "last_message"


class Selection(_Wire):
    generation: Generation | None = None
    inbox_id: InboxID | None


class Interrupt(_Wire):
    action: Literal["interrupt"] = "interrupt"
    selection: Selection
    operation_key: Token
    message: Annotated[str, Field(min_length=1, max_length=64 * 1024, pattern=r"\S")]


class AgentCall(_Wire):
    target: UUID7
    generation: Generation | None = None
    nonce: Token
    operation: Annotated[Snapshot | LastMessage | Interrupt, Field(discriminator="action")]


class TurnSnapshot(_Wire):
    kind: Literal["snapshot"] = "snapshot"
    selection: Selection


class LastMessageResult(_Wire):
    kind: Literal["last_message"] = "last_message"
    text: str | None


class InterruptResult(_Wire):
    kind: Literal["interrupt"] = "interrupt"
    interrupted: bool


class AgentCallReply(_Wire):
    attempt: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    value: Annotated[
        TurnSnapshot | LastMessageResult | InterruptResult, Field(discriminator="kind")
    ]


class RemoteSpawnCall(_Wire):
    nonce: Token
    operation_key: Token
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
