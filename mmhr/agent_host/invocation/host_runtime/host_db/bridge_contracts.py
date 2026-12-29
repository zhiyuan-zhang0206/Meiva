"""Requests and results of a native session claiming its Meiva identity."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from base.api_contracts.host.transport.external_bridge import BindingId, BridgeBinding, BridgeWire
from base.api_contracts.host.transport.web.submissions import RequiredLabel

type BridgeProvider = Literal["claude_code", "codex", "antigravity"]
type NativeSessionId = Annotated[
    str, StringConstraints(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
]


class BridgeClaim(BridgeWire):
    provider: BridgeProvider = Field(description="The harness this session runs in.")
    native_session_id: NativeSessionId = Field(
        description=(
            "This session's own ID, a lowercase UUID: $CLAUDE_CODE_SESSION_ID in Claude Code, "
            "$CODEX_THREAD_ID in Codex, the conversation (Cascade) ID in Antigravity. "
            "Read it from the environment; never invent one."
        )
    )
    label: RequiredLabel = Field(
        description="A short role label for the fleet directory, used when the Agent is created."
    )


class BridgeClaimResult(BridgeBinding):
    agent_alias: int | None
    workspace: str
    instructions: str


class RevokeBridgeBinding(BridgeWire):
    binding_id: BindingId
