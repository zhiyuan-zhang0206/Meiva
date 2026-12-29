# meiva:note
# The host side of the lifecycle and shell capability family: shell-session allocation,
# renewal, release, listing and background completion, plus the calling agent's own harness
# restart and timeline read. `LifecycleAccess` is the port the host root supplies;
# `LifecycleOperations` adds the public service methods; both transports share this one
# implementation and the capability service never imports the interactions layer.
# meiva:link mmhr/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

from base.api_contracts.conversation.timeline.timeline_v4 import TimelinePageV4
from base.api_contracts.host.capabilities.host_capability_wire.agents.self import (
    ReadSelfTimeline,
    RestartSelf,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.requests import (
    AllocateShellSession,
    CompleteBackgroundShell,
    ReleaseShellSession,
    RenewShellSession,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.results import (
    ShellSessionAllocated,
    ShellSessionRenewed,
    ShellSessionsListed,
)

from .callers import AgentCaller, DetachedShellCaller


class ShellSessions(Protocol):
    def allocate(
        self,
        agent: UUID,
        request: AllocateShellSession,
        *,
        alias: int | None = None,
        workspace: Path | None = None,
    ) -> ShellSessionAllocated: ...

    def renew(self, agent: UUID, request: RenewShellSession) -> ShellSessionRenewed: ...

    def release(self, agent: UUID, session_id: int) -> None: ...

    def list_active(self, agent: UUID) -> ShellSessionsListed: ...

    def complete_background(
        self,
        agent: UUID,
        session_id: int,
        exit_code: int,
        *,
        completion_token: str | None = None,
        verify_token: bool = False,
        timed_out: bool = False,
    ) -> bool: ...


@dataclass(slots=True)
class LifecycleAccess:
    shells: ShellSessions | None = None
    restart: Callable[[UUID, RestartSelf], Awaitable[None]] | None = None
    timeline: Callable[[UUID, ReadSelfTimeline], Awaitable[TimelinePageV4]] | None = None


class LifecycleCapability:
    def __init__(
        self,
        access: LifecycleAccess,
        *,
        alias_for: Callable[[UUID], int | None],
    ) -> None:
        self._access = access
        self._alias_for = alias_for

    @property
    def shells_available(self) -> bool:
        return self._access.shells is not None

    @property
    def restart_available(self) -> bool:
        return self._access.restart is not None

    @property
    def timeline_available(self) -> bool:
        return self._access.timeline is not None

    def _shells(self) -> ShellSessions:
        shells = self._access.shells
        if shells is None:
            raise RuntimeError("Shell sessions are not configured on this host")
        return shells

    async def allocate_shell(
        self, request: AllocateShellSession, caller: AgentCaller
    ) -> ShellSessionAllocated:
        shells = self._shells()
        alias_for = self._alias_for if caller.alias_for is None else caller.alias_for
        return await asyncio.to_thread(
            shells.allocate,
            caller.agent,
            request,
            alias=alias_for(caller.agent),
            workspace=caller.workspace,
        )

    async def renew_shell(
        self, request: RenewShellSession, caller: AgentCaller
    ) -> ShellSessionRenewed:
        shells = self._shells()
        return await asyncio.to_thread(shells.renew, caller.agent, request)

    async def release_shell(self, request: ReleaseShellSession, caller: AgentCaller) -> None:
        shells = self._shells()
        await asyncio.to_thread(shells.release, caller.agent, request.session_id)

    async def list_shells(self, caller: AgentCaller) -> ShellSessionsListed:
        shells = self._shells()
        return await asyncio.to_thread(shells.list_active, caller.agent)

    async def complete_background_shell(
        self, request: CompleteBackgroundShell, caller: AgentCaller | DetachedShellCaller
    ) -> bool:
        shells = self._shells()
        if isinstance(caller, AgentCaller):
            return await asyncio.to_thread(
                shells.complete_background,
                caller.agent,
                request.session_id,
                request.exit_code,
            )
        if caller.agent is None or caller.completion_token is None:
            raise PermissionError("Detached shell completion requires an agent and token")
        return await asyncio.to_thread(
            shells.complete_background,
            caller.agent,
            request.session_id,
            request.exit_code,
            completion_token=caller.completion_token,
            verify_token=True,
        )

    async def restart_self(self, request: RestartSelf, caller: AgentCaller) -> None:
        restart = self._access.restart
        if restart is None:
            raise RuntimeError("Harness restart is not configured on this host")
        await restart(caller.agent, request)

    async def read_self_timeline(
        self, request: ReadSelfTimeline, caller: AgentCaller
    ) -> TimelinePageV4:
        reader = self._access.timeline
        if reader is None:
            raise RuntimeError("Self timeline is not configured on this host")
        return await reader(caller.agent, request)


class LifecycleOperations:
    _lifecycle: LifecycleCapability

    @property
    def supports_shells(self) -> bool:
        return self._lifecycle.shells_available

    @property
    def supports_restart(self) -> bool:
        return self._lifecycle.restart_available

    @property
    def supports_timeline(self) -> bool:
        return self._lifecycle.timeline_available

    async def allocate_shell(
        self, request: AllocateShellSession, caller: AgentCaller
    ) -> ShellSessionAllocated:
        return await self._lifecycle.allocate_shell(request, caller)

    async def renew_shell(
        self, request: RenewShellSession, caller: AgentCaller
    ) -> ShellSessionRenewed:
        return await self._lifecycle.renew_shell(request, caller)

    async def release_shell(self, request: ReleaseShellSession, caller: AgentCaller) -> None:
        await self._lifecycle.release_shell(request, caller)

    async def list_shells(self, caller: AgentCaller) -> ShellSessionsListed:
        return await self._lifecycle.list_shells(caller)

    async def complete_background_shell(
        self, request: CompleteBackgroundShell, caller: AgentCaller | DetachedShellCaller
    ) -> bool:
        return await self._lifecycle.complete_background_shell(request, caller)

    async def restart_self(self, request: RestartSelf, caller: AgentCaller) -> None:
        await self._lifecycle.restart_self(request, caller)

    async def read_self_timeline(
        self, request: ReadSelfTimeline, caller: AgentCaller
    ) -> TimelinePageV4:
        return await self._lifecycle.read_self_timeline(request, caller)
