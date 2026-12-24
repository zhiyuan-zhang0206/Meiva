from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.native_process.ownership import OwnedProcess
from meiva_meta_harness.agent_host.invocation.host_schedules import ScheduleRun


class UnverifiedCallerError(PermissionError): ...


# meiva:note
# The SDK registration of one provider process (a Claude Code or Codex CLI, an Antigravity
# transport, a Meiva Harness execute_code child). It names the agent the process was opened for, not a
# host turn: the process answers turns the CLI starts by itself and runs background sub-agents and
# shells after the turn that opened it settled, and all of them may call `meiva.*`. A call is
# admitted while the agent is on this host and active
# and the caller descends from `process`. Stopping an agent interrupts or closes the process; the
# SDK does not refuse a stopped turn's callers.
@dataclass(frozen=True, slots=True)
class LaunchSession:
    process: OwnedProcess
    agent: UUID
    workspace: Path


# The SDK registration of one schedule script run: a caller only while the engine still lists
# this run as its running slot.
@dataclass(frozen=True, slots=True)
class ScheduleProcess:
    process: OwnedProcess
    run: ScheduleRun
