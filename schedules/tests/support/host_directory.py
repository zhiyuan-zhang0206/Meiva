# meiva:note
# A host SDK listener on a real Unix socket that speaks the agent-directory requests the
# schedules send, bound into the current SDK context for the length of a block.
#
# It answers `ReadAgentDirectory` page by page from the pages a test scripts, reads of one
# agent's status and last message from the `agents` table a test fills, and accepts the
# schedule message, interrupt and spawn requests with the results the real host gives; an
# action listed in `refuse`, and a status read of an agent listed in `refuse_status`, is refused
# instead. Every request is recorded as the wire model the
# SDK sent, so a test asserts what crossed the socket. A directory request no page was scripted
# for, and a read of an agent the table does not hold, is refused, so a loop that asks for
# something nobody expected fails instead of reading an empty answer. Each spawn answers the
# next alias after `spawned_agent_id`.
#
# The block binds both socket names: the schedule socket (directory reads and messages) and the
# agent socket (spawn, interrupt and agent reads). A host schedule process today holds only the
# schedule socket, so its agent-socket calls are refused by name
# (meiva/tests/namespaces/agents/test_schedule_process_refusals.py); binding both exercises the
# schedule scripts' own logic against the surface `HostScheduleEngine` is to give them.

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal

from base.agents.incarnation.host_sdk import (
    AgentDirectoryRead,
    AgentDirectoryRow,
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    InterruptAgent,
    ReadAgentDirectory,
    ReadAgentLastMessage,
    ReadAgentStatus,
    ReservedScheduleCall,
    ReserveScheduleCall,
    SendAccepted,
    SendFromSchedule,
    SpawnAccepted,
    SpawnAgent,
)
from base.agents.incarnation.tests.host_sdk_stub import HostSDKAnswer, HostSDKStub, host_sdk_stub
from meiva.sdk_surface import process_context

__all__ = [
    "AgentReply",
    "AgentRowSpec",
    "DirectoryPage",
    "ServedHost",
    "serve_host",
]

_STAMP = datetime(2026, 10, 1, tzinfo=UTC)


@dataclass(frozen=True)
class AgentRowSpec:
    agent_id: int
    label: str | None
    status: Literal["running", "idling"] = "idling"
    spawner: str = "user"


# meiva:note
# One scripted directory page: the request it answers (`query` and the cursor the caller sent
# as `before_id`) and the rows and `next_cursor` it returns.
@dataclass(frozen=True)
class DirectoryPage:
    query: str
    before_id: int | None
    agents: tuple[AgentRowSpec, ...]
    next_cursor: int | None


# meiva:note
# What the host answers when one agent is read directly: its status and the text of its
# latest turn (`None` before it has produced any).
@dataclass(frozen=True)
class AgentReply:
    status: Literal["running", "idling"]
    last_message: str | None = None


@dataclass
class ServedHost:
    stub: HostSDKStub | None = None
    agents: dict[int, AgentReply] = field(default_factory=dict[int, AgentReply])
    spawned_agent_id: int = 400

    @property
    def requests(self) -> list[HostSDKRequest]:
        assert self.stub is not None
        return self.stub.requests

    def directory_cursors(self) -> list[int | None]:
        return [r.before_id for r in self.requests if isinstance(r, ReadAgentDirectory)]

    def messages(self) -> list[SendFromSchedule]:
        return [r for r in self.requests if isinstance(r, SendFromSchedule)]

    def spawns(self) -> list[SpawnAgent]:
        return [r for r in self.requests if isinstance(r, SpawnAgent)]

    def interrupts(self) -> list[InterruptAgent]:
        return [r for r in self.requests if isinstance(r, InterruptAgent)]

    def status_reads(self) -> list[int]:
        return [r.target for r in self.requests if isinstance(r, ReadAgentStatus)]

    def last_message_reads(self) -> list[int]:
        return [r.target for r in self.requests if isinstance(r, ReadAgentLastMessage)]


def _row(spec: AgentRowSpec) -> AgentDirectoryRow:
    return AgentDirectoryRow(
        agent_id=spec.agent_id,
        label=spec.label,
        status=spec.status,
        spawner=spec.spawner,
        machine="test-machine",
        last_active_at=_STAMP,
        display_to_user=False,
    )


def _answer(
    served: ServedHost,
    pages: tuple[DirectoryPage, ...],
    refuse: frozenset[str],
    refuse_status: frozenset[int],
) -> HostSDKAnswer:
    def answer(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
        if request.action in refuse or (
            isinstance(request, ReadAgentStatus) and request.target in refuse_status
        ):
            return HostSDKRefusal(reason="unavailable")
        match request:
            case ReadAgentDirectory(query=query, before_id=before_id):
                for page in pages:
                    if (page.query, page.before_id) == (query, before_id):
                        return AgentDirectoryRead(
                            agents=tuple(_row(spec) for spec in page.agents),
                            next_cursor=page.next_cursor,
                        )
                return HostSDKRefusal(reason="unavailable")
            case ReadAgentStatus(target=target) | ReadAgentLastMessage(target=target):
                known = served.agents.get(target)
                if known is None:
                    return HostSDKRefusal(reason="unknown_alias")
                if isinstance(request, ReadAgentStatus):
                    return AgentStatusRead(status=known.status)
                return AgentLastMessageRead(text=known.last_message)
            case ReserveScheduleCall():
                reserved = sum(isinstance(r, ReserveScheduleCall) for r in served.requests)
                return ReservedScheduleCall(ordinal=reserved)
            case SendFromSchedule():
                return SendAccepted()
            case SpawnAgent():
                return SpawnAccepted(alias=served.spawned_agent_id + len(served.spawns()) - 1)
            case InterruptAgent():
                return AgentInterruptResult(interrupted=True)
            case _:
                return HostSDKRefusal(reason="invalid_request")

    return answer


@contextmanager
def serve_host(
    pages: tuple[DirectoryPage, ...] = (),
    *,
    refuse: frozenset[str] = frozenset(),
    refuse_status: frozenset[int] = frozenset(),
) -> Generator[ServedHost]:
    served = ServedHost()
    with host_sdk_stub(_answer(served, pages, refuse, refuse_status)) as stub:
        served.stub = stub
        bound = process_context.current_context()
        environ = {**(bound.environ or {}), **stub.environ, **stub.schedule_environ}
        process_context.bind_context(replace(bound, environ=environ))
        try:
            yield served
        finally:
            process_context.bind_context(bound)
