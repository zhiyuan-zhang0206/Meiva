"""Wire contracts of the host peer capability shared by the SDK and MCP projections."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict

from .agent_roster import AgentDirectoryRow
from .live_chat import AgentRunStatus
from .runtime_event import LegacyAgentAlias


def _clean_target(value: LegacyAgentAlias | str) -> LegacyAgentAlias | str:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("agent must name a peer")
        return stripped
    return value


type AgentTarget = Annotated[LegacyAgentAlias | str, AfterValidator(_clean_target)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class GetStatusQuery(_Strict):
    """MCP `get_status` names one peer by numeric alias or UUID."""

    agent: AgentTarget


class GetLastMessageQuery(_Strict):
    """MCP `get_last_message` names one peer by numeric alias or UUID."""

    agent: AgentTarget


class ListMachinesQuery(_Strict):
    """MCP host inventory takes no arguments."""


class AgentStatusRow(AgentDirectoryRow):
    status: AgentRunStatus


class AgentMessageRow(AgentDirectoryRow):
    text: str | None


class HostRow(_Strict):
    name: str
    status: Literal["online", "offline", "unknown"]
    local: bool
    harnesses: tuple[str, ...]


class HostListResult(_Strict):
    machines: tuple[HostRow, ...]
