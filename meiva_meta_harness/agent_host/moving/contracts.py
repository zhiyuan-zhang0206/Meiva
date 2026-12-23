"""What the two Hosts of a move say to each other."""

from collections.abc import Iterator
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, StrictJSON
from meiva_meta_harness.agent_host.transfer.manifest import Root


class CheckRequest(StrictJSON):
    """Whether the target can take an Agent; only `agent` and `source` when asking if it has it."""

    agent: UUID
    source: str
    commit: str | None = None
    harness: Harness | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    size_bytes: int = 0


class CheckReply(StrictJSON):
    present: bool
    """The target already has this Agent."""
    refusal: str | None
    roots: dict[Root, str]
    """Where the target keeps each root a bundle names."""


class ActivateRequest(StrictJSON):
    transfer_id: str
    entry: AgentConfig
    """The registry entry as the target keeps it, with the workspace at its path there."""
    runtime: tuple[str | None, bool] | None = None
    next_shell: int | None = None


class Activation(StrEnum):
    ACTIVATED = "activated"
    REFUSED = "refused"
    """The target does not have the Agent and will not: the source keeps it."""
    UNKNOWN = "unknown"
    """The target has neither the Agent nor what was sent; only a person can say where it is."""


class ActivateReply(StrictJSON):
    outcome: Activation
    reason: str | None = None


class Target(Protocol):
    """The Host an Agent moves to, as the source reaches it."""

    async def check(self, request: CheckRequest) -> CheckReply: ...

    async def receive(self, transfer_id: str, bundle: Iterator[bytes]) -> None:
        """Return once every file of the bundle is staged and verified there."""
        ...

    async def activate(self, request: ActivateRequest) -> ActivateReply: ...
