# meiva:note
# The caller principals of the capability operation table: the SDK agent process, the SDK
# schedule process, and the verified external MCP caller context. Kept apart from the service
# so the table, routes and self-operation helpers can share them without a module cycle.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.cluster.authority.peer_contract.authority import AuthorityState
from base.native_process.ownership import OwnedProcess
from services.agent_runner.external_mcp.client_inbox import ClientInbox

from .schedule_process import ScheduleProcess


@dataclass(frozen=True, slots=True)
class CapabilityRouting:
    resolve_target: Callable[[int | str], UUID | None]
    alias_for: Callable[[UUID], int | None]


@dataclass(frozen=True, slots=True)
class AgentCaller:
    agent: UUID
    allowed: Callable[[str], bool]
    require_active: Callable[[], None]
    authorize_source: Callable[[Connection], None]
    spawn_scope: Callable[[], AbstractContextManager[None]]
    workspace: Path | None = None
    alias_for: Callable[[UUID], int | None] | None = None


@dataclass(frozen=True, slots=True)
class ExternalCaller:
    caller: str | None
    client_principal: str | None = None
    client_pairing: str | None = None
    client_inbox: ClientInbox | None = None


@dataclass(frozen=True, slots=True)
class ScheduleProcessCaller:
    process: ScheduleProcess
    peer: OwnedProcess
    require_active: Callable[[], None]


@dataclass(frozen=True, slots=True)
class DetachedShellCaller:
    agent: UUID | None
    completion_token: str | None


# meiva:note
# The operator principal: an authenticated operator call (Browser HTTP session or gateway
# bearer, or a cluster peer relaying one). It is explicit at the service so an agent or external
# MCP caller can never reach an operator binding.
@dataclass(frozen=True, slots=True)
class OperatorCaller:
    node: str
    transport: Literal["local", "session", "peer"] = "local"


type OperatorAuthorize = Callable[[AuthorityState], None]
