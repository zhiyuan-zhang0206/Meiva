from typing import Annotated

from pydantic import UUID7, BaseModel, ConfigDict, Field

from base.api_contracts.host.transport.web.submissions import RequiredLabel
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.events import AgentAlias
from mmhr.agent_host.invocation.host_runtime.user_views.agent_call_contracts import (
    Interrupt,
    InterruptResult,
    LastMessage,
    LastMessageResult,
    ReadStatus,
    Snapshot,
    StatusResult,
    Token,
    TurnSnapshot,
)

AGENT_CALL = "agent.sdk.call"
# A call or spawn of the sending node itself, for a caller that is no Agent (an external MCP
# client). A node call names its target as the packet's `agent`, a node spawn its external spawner.
AGENT_CALL_NODE = "agent.sdk.call-node"
AGENT_CALL_REPLY = "agent.sdk.reply"
AGENT_SPAWN = "agent.sdk.spawn"
AGENT_SPAWN_NODE = "agent.sdk.spawn-node"
AGENT_SPAWN_REPLY = "agent.sdk.spawn.reply"
SPAWN_ACTIONS = frozenset({AGENT_SPAWN, AGENT_SPAWN_NODE})


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class AgentCall(_Wire):
    target: UUID7
    nonce: Token
    operation: Annotated[
        Snapshot | ReadStatus | LastMessage | Interrupt, Field(discriminator="action")
    ]


class AgentCallReply(_Wire):
    attempt: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    value: Annotated[
        TurnSnapshot | StatusResult | LastMessageResult | InterruptResult,
        Field(discriminator="kind"),
    ]


class RemoteSpawnCall(_Wire):
    nonce: Token
    prompt: Annotated[str, Field(min_length=1, max_length=16_384)] | None = None
    label: RequiredLabel | None = None
    harness: Harness | None = None
    model: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")] | None = None
    reasoning_effort: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    display_to_user: bool = False
    fork_from: UUID7 | None = None


class RemoteSpawnReply(_Wire):
    attempt: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    agent: UUID7
    alias: AgentAlias | None
    # What is left undone of an Agent that exists. Sent only then: every status that says a call
    # failed also says that nothing was created.
    unfinished: str | None = None
