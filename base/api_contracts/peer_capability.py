"""Wire contracts of the host peer capability shared by the SDK and MCP projections."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

from .agent_contract import Harness
from .agent_roster import AgentDirectoryRow
from .caller_identity import CallerAgent
from .inbox_delivery import StrictInboxDelivery
from .live_chat import AgentRunStatus
from .runtime_event import LegacyAgentAlias


def _clean_target(value: LegacyAgentAlias | str) -> LegacyAgentAlias | str:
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


type AgentTarget = Annotated[LegacyAgentAlias | str, AfterValidator(_clean_target)]
type AgentHarness = Annotated[Harness, BeforeValidator(_agent_harness)]
type SpawnOperationKey = Annotated[str, Field(min_length=1, max_length=256)]
type SpawnPrompt = Annotated[str, Field(min_length=1, max_length=16_384)]
type SpawnLabel = Annotated[str, Field(min_length=1, max_length=256)]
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
    content: Annotated[str, Field(min_length=1, pattern=r"\S")]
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
    """MCP `spawn_agent`: spawn or fork one worker across a configured harness."""

    caller: CallerAgent
    model: SpawnModel
    harness: AgentHarness | None = None
    prompt: SpawnPrompt | None = None
    label: SpawnLabel | None = None
    reasoning_effort: str | None = None
    machine: str | None = None
    display_to_user: bool = False
    operation_key: SpawnOperationKey | None = None
    fork_from: AgentTarget | None = None


class InterruptAgentQuery(_Strict):
    """MCP `interrupt_agent` names one peer to interrupt, optionally with a message."""

    agent: AgentTarget
    message: str | None = None
    operation_key: str | None = None


class ListMachinesQuery(_Strict):
    """MCP host inventory takes no arguments."""


class AgentStatusRow(AgentDirectoryRow):
    status: AgentRunStatus


class AgentMessageRow(AgentDirectoryRow):
    text: str | None


class SendMessageResult(_Strict):
    uuid: str
    alias: LegacyAgentAlias | None
    label: str | None
    delivered: Literal[True]
    inbox_id: int | None


def _missing(value: object) -> bool:
    return value is None


class SpawnAgentResult(_Strict):
    alias: LegacyAgentAlias
    uuid: str | None
    harness: AgentHarness | None
    model: SpawnModel
    machine: str
    fork_from: AgentTarget | None = Field(default=None, exclude_if=_missing)


class InterruptAgentResult(_Strict):
    uuid: str
    alias: LegacyAgentAlias | None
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
