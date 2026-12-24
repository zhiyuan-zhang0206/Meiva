"""What the two Hosts of a move say to each other."""

from collections.abc import Iterator
from enum import StrEnum
from typing import Annotated, Protocol
from uuid import UUID

from pydantic import Field

from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import AgentAlias
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    PendingRuntime,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, StrictJSON
from meiva_meta_harness.agent_host.transfer.manifest import Root

# The local command a Host takes to move an Agent.
MOVE_PATH = "/host-local/agents/move"
# It names files on both Hosts, so only the shape the source makes is taken.
TransferId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class MoveLine(StrictJSON):
    """One line of the reply to the move command: progress, or how it ended."""

    line: str | None = None
    done: bool = False
    error: str | None = None
    unfinished: str | None = None
    """With `error`: the target of a committed move that still has to be run to its end."""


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
    transfer_id: TransferId
    entry: AgentConfig
    """The registry entry as the target keeps it, with the workspace at its path there."""
    runtime: tuple[str | None, bool] | None = None
    runtime_change: PendingRuntime | None = None
    """Saved for the end of a turn, and not applied yet."""
    next_shell: int | None = None
    alias: AgentAlias | None = None
    """The Agent's number: the Host an Agent is on has it."""


class Activation(StrEnum):
    ACTIVATED = "activated"
    REFUSED = "refused"
    """The target does not have the Agent and will not: the source keeps it."""
    UNKNOWN = "unknown"
    """The target has neither the Agent nor what was sent; only a person can say where it is."""


class ActivateReply(StrictJSON):
    outcome: Activation
    reason: str | None = None


class AbandonRequest(StrictJSON):
    """Give up a transfer, unless the target has accepted it."""

    agent: UUID
    transfer_id: TransferId


class AbandonReply(StrictJSON):
    accepted: bool
    """The target took the Agent by this transfer, even if it has since moved on."""
    left: tuple[str, ...] = ()
    """What had been placed there and was changed since: it stays."""


class Target(Protocol):
    """The Host an Agent moves to, as the source reaches it."""

    async def check(self, request: CheckRequest) -> CheckReply: ...

    async def receive(self, transfer_id: str, bundle: Iterator[bytes]) -> None:
        """Return once every file of the bundle is staged and verified there."""
        ...

    async def activate(self, request: ActivateRequest) -> ActivateReply: ...

    async def abandon(self, request: AbandonRequest) -> AbandonReply:
        """After a reply that it has not accepted the transfer, it never will."""
        ...
