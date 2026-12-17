from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from itertools import count
from pathlib import Path
from threading import Lock
from typing import Protocol
from uuid import UUID

from base.agents.incarnation.host_sdk import (
    AgentDirectoryRead,
    ReadAgentDirectory,
)
from base.native_process.ownership import OwnedProcess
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
    async def read_collaborators(self, request: ReadAgentDirectory) -> AgentDirectoryRead: ...


# meiva:note
# The SDK registration of one provider process (a Claude Code or Codex CLI, an Antigravity
# transport, a native execute_code child). It names the agent and the host generation the process
# was opened for, not a host turn: the process answers turns the CLI starts by itself and runs
# background sub-agents and shells after the turn that opened it settled, and all of them may call
# `meiva.*`. A call is admitted while the agent is writable on this host at `generation` and the
# caller descends from `process`. Stopping an agent interrupts or closes the process; the SDK does
# not refuse a stopped turn's callers.
@dataclass(frozen=True, slots=True)
class LaunchSession:
    process: OwnedProcess
    agent: UUID
    generation: int
    workspace: Path
    workspace_reads: dict[str, WorkspaceReadPermit]
    disabled: tuple[str, ...]


# meiva:note
# The SDK registration of one schedule script run: the process the engine started and the slot
# it runs for. It is valid only while the engine still lists the run as running.
@dataclass(frozen=True, slots=True)
class ScheduleProcess:
    process: OwnedProcess
    schedule_id: int
    nominal: datetime
    ordinals: Iterator[int] = field(default_factory=lambda: count(1))
    calls: dict[tuple[int, str, int | float, int], tuple[UUID, str | None]] = field(
        default_factory=dict
    )
    lock: Lock = field(default_factory=Lock)
