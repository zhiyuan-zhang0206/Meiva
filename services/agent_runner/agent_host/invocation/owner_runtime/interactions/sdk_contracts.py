from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from typing import Literal, Protocol
from uuid import UUID

from base.agents.inbox.owner_write import NotCurrentOwnerError
from base.agents.incarnation.owner_sdk import (
    AgentDirectoryRead,
    OwnerSDKRead,
    OwnerSDKRefusal,
    OwnerSDKResult,
    ReadAgentDirectory,
)
from base.daemon.schedules.occurrence import OccurrenceKey
from base.native_process.ownership import OwnedProcess
from services.agent_runner.agent_host.invocation.owner_turn import require_running_claim
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerTurnInput
from services.agent_runner.agent_host.invocation.provider.agy_mcp_workspace import (
    PinnedWorkspaceRead,
)


class UnverifiedCallerError(PermissionError): ...


def sdk_allowed(disabled: tuple[str, ...], path: str) -> bool:
    return not any(path == item or path.startswith(item + ".") for item in disabled)


@dataclass(slots=True)
class WorkspaceReadPermit:
    scope: PinnedWorkspaceRead
    session: UUID | None = None
    used: bool = False


class ScheduleClusterDirectory(Protocol):
    def capabilities(
        self, owner: str | UUID, slot: OccurrenceKey
    ) -> frozenset[Literal["agents", "schedules"]]: ...

    async def read(self, request: OwnerSDKRead) -> OwnerSDKResult | OwnerSDKRefusal: ...

    async def read_collaborators(self, request: ReadAgentDirectory) -> AgentDirectoryRead: ...


@dataclass(frozen=True, slots=True)
class LaunchSession:
    process: OwnedProcess
    turn: OwnerTurnInput
    workspace: Path
    workspace_reads: Mapping[str, WorkspaceReadPermit]
    disabled: tuple[str, ...]

    def require_claim(self, conn: Connection, generation: int) -> None:
        if generation != self.turn.generation:
            raise NotCurrentOwnerError("Provider tool belongs to a superseded owner")
        claim = require_running_claim(conn, self.turn)
        if claim.cancel_requested:
            raise UnverifiedCallerError("Provider turn has a stop request")


@dataclass(frozen=True, slots=True)
class ScheduleProcess:
    process: OwnedProcess
    owner: UUID | str
    slot: OccurrenceKey
    generation: int
    targets: Mapping[int, UUID]
    ordinals: Iterator[int] = field(default_factory=lambda: count(1))
    calls: dict[tuple[int, str, int | float, int], tuple[UUID, str | None]] = field(
        default_factory=dict
    )
    lock: Lock = field(default_factory=Lock)
