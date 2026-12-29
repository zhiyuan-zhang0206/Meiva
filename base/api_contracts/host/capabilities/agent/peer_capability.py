"""Wire contracts of the host peer capability shared by the SDK and MCP projections."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

from base.api_contracts.conversation.inbox.inbox_delivery import StrictInboxDelivery
from base.api_contracts.harness.values import AgentRunStatus
from base.api_contracts.host.agents.agent_roster import AgentDirectoryRow
from base.api_contracts.host.capabilities.agent.caller_identity import CallerAgent
from base.api_contracts.host.transport.web.submissions import RequiredLabel as SpawnLabel
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.agent.agent_liveness import AgentLivenessState
from base.api_contracts.runtime.events import AgentAlias, UnavailableHosts


def _clean_target(value: AgentAlias | str) -> AgentAlias | str:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("agent must name a peer")
        return stripped
    return value


def _agent_harness(value: object) -> object:
    if isinstance(value, str):
        return Harness(value)
    return value


type AgentTarget = Annotated[AgentAlias | str, AfterValidator(_clean_target)]
type AgentHarness = Annotated[Harness, BeforeValidator(_agent_harness)]
type SpawnPrompt = Annotated[str, Field(min_length=1, max_length=16_384)]
type SpawnModel = Annotated[str, Field(pattern=r"\S")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class GetStatusQuery(_Strict):
    """MCP `get_status` names one peer by numeric alias or UUID."""

    agent: AgentTarget


class GetLastMessageQuery(_Strict):
    """MCP `get_last_message` names one peer by numeric alias or UUID."""

    agent: AgentTarget


class SendMessageQuery(_Strict):
    """MCP `send_message`: deliver one agent-to-agent message from a verified caller."""

    caller: CallerAgent
    to: AgentTarget
    content: str
    operation_key: str | None = None
    delivery: StrictInboxDelivery | None = Field(
        default=None,
        description=(
            "Every message is appended to the target's pending queue in arrival order. `steer` "
            "(the default) also asks a running turn to flush all pending messages together at its "
            "next tool-call boundary; `queue` only enqueues for the next steer or turn end. An "
            "idle target starts one turn with its pending queue either way."
        ),
    )


class SpawnAgentQuery(_Strict):
    """MCP `spawn_agent`: spawn one worker, or fork an agent when `fork_from` is set."""

    caller: CallerAgent
    model: SpawnModel | None = None
    harness: AgentHarness | None = None
    prompt: SpawnPrompt | None = None
    label: SpawnLabel | None = None
    reasoning_effort: str | None = None
    machine: str | None = None
    display_to_user: bool = False
    fork_from: AgentTarget | None = None

    @model_validator(mode="after")
    def require_fresh_fields(self) -> Self:
        if self.fork_from is None and (self.model is None or self.label is None):
            raise ValueError("spawn_agent requires model and label when fork_from is omitted")
        return self


class InterruptAgentQuery(_Strict):
    """MCP `interrupt_agent` names one peer to interrupt, optionally with a message."""

    agent: AgentTarget
    message: str | None = None
    operation_key: str | None = None


class ListMachinesQuery(_Strict):
    """MCP host inventory takes no arguments."""


def _unset(value: object) -> bool:
    return value is None


def _complete(hosts: tuple[str, ...]) -> bool:
    return not hosts


class AgentStatusRow(AgentDirectoryRow):
    status: AgentRunStatus
    working: bool | None = Field(default=None, exclude_if=_unset)
    active: bool | None = Field(default=None, exclude_if=_unset)
    liveness: AgentLivenessState | None = Field(default=None, exclude_if=_unset)
    last_seen_at: AwareDatetime | None = Field(default=None, exclude_if=_unset)
    unavailable_hosts: UnavailableHosts = Field(default=(), exclude_if=_complete)


class AgentMessageRow(AgentDirectoryRow):
    text: str | None


class SpawnAgentResult(_Strict):
    uuid: str
    alias: AgentAlias | None
    harness: AgentHarness | None
    model: SpawnModel
    machine: str


class InterruptAgentResult(_Strict):
    uuid: str
    alias: AgentAlias | None
    label: str | None
    interrupted: bool
    inbox_id: int | None


class HostRow(_Strict):
    name: str
    status: Literal["online", "offline", "unknown"]
    local: bool
    harnesses: tuple[str, ...]


class HostListResult(_Strict):
    machines: tuple[HostRow, ...]
