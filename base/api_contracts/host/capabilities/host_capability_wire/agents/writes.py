"""Requests and replies on the Host capability socket."""

from typing import ClassVar, Literal

from pydantic import (
    UUID7,
    Field,
    model_validator,
)

from base.api_contracts.conversation.inbox.inbox_delivery import StrictInboxDelivery
from base.api_contracts.host.capabilities.agent.peer_capability import (
    SpawnLabel,
    SpawnModel,
    SpawnPrompt,
)
from base.api_contracts.host.capabilities.host_capability_wire import (
    SDK_CATALOGUE_TIMEOUT_SECONDS,
    SDK_SLOW_TIMEOUT_SECONDS,
    SdkWire,
    omit_none,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.events import AgentAlias


class SpawnAgent(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_CATALOGUE_TIMEOUT_SECONDS
    action: Literal["spawn"] = "spawn"
    prompt: SpawnPrompt | None = None
    label: SpawnLabel | None = None
    harness: Harness | None = None
    model: SpawnModel | None = None
    reasoning_effort: str | None = None
    machine: str | None = None
    display_to_user: bool = False
    fork_from: UUID7 | AgentAlias | str | None = Field(default=None, exclude_if=omit_none)

    @model_validator(mode="after")
    def _require_fresh_fields(self) -> "SpawnAgent":
        if self.fork_from is None and (self.label is None or self.model is None):
            raise ValueError("spawn requires label and model when fork_from is omitted")
        return self


class SpawnAccepted(SdkWire):
    result: Literal["spawned"] = "spawned"
    agent: UUID7
    alias: AgentAlias | None


class SendToAgent(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    action: Literal["send"] = "send"
    target: UUID7 | AgentAlias
    operation_key: str
    content: str
    delivery: StrictInboxDelivery | None = None


class SendDelivered(SdkWire):
    """The target's inbox holds the message."""

    result: Literal["delivered"] = "delivered"
