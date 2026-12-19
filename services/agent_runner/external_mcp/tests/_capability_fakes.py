"""Protocol-level fixture tools for the external-MCP unit-test fake backend.

The real capability service, operation bindings and bridge are exercised in
`host_runtime/tests/test_external_mcp_bridge.py`; these stubs only mount the
shared MCP tool protocol over fixed fixtures.
"""

from __future__ import annotations

from typing import Protocol

from base.api_contracts.agent_roster import AgentDirectoryPage, AgentDirectoryQuery
from base.api_contracts.memory_search import (
    MemoryReadQuery,
    MemoryReadResult,
    MemorySearchQuery,
    MemorySearchResult,
)
from base.api_contracts.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    GetLastMessageQuery,
    GetStatusQuery,
    HostListResult,
    HostRow,
    InterruptAgentQuery,
    InterruptAgentResult,
    ListMachinesQuery,
    SendMessageQuery,
    SendMessageResult,
    SpawnAgentQuery,
    SpawnAgentResult,
)
from base.api_contracts.schedule_capability import (
    CapabilityScheduleActionRow,
    CapabilityScheduleRow,
    CreateScheduleQuery,
    GetScheduleQuery,
    ListSchedulesQuery,
    ManageScheduleQuery,
    ScheduleListResult,
)
from services.agent_runner.external_mcp.protocol import McpTool, McpToolContext


class CapabilityFake(Protocol):
    async def directory_reply(
        self, query: AgentDirectoryQuery, context: McpToolContext
    ) -> AgentDirectoryPage[int]: ...

    def record_peer_call(self, name: str, fields: dict[str, object]) -> None: ...


_SCHEDULE = CapabilityScheduleRow(
    id=1,
    name="nightly-audit",
    description=None,
    trigger_kind="cron",
    target_agent_uuid=None,
    target_alias=None,
    creator_agent_uuid=None,
    creator_alias=None,
    message=None,
    run_at=None,
    cron_expr=None,
    interval_seconds=None,
    timezone="UTC",
    timeout_seconds=600,
    next_launch_at=None,
    enabled=True,
    status="scheduled",
    last_error=None,
    machine="mini",
    created_at=None,
    updated_at=None,
    source="machine",
    read_only=False,
)
_CREATED_SCHEDULE = _SCHEDULE.model_copy(update={"id": 2, "name": "ping-worker"})


async def _list_schedules(
    _query: ListSchedulesQuery, _context: McpToolContext
) -> ScheduleListResult:
    return ScheduleListResult(schedules=(_SCHEDULE,))


async def _get_schedule(
    _query: GetScheduleQuery, _context: McpToolContext
) -> CapabilityScheduleRow:
    return _SCHEDULE


async def _create_schedule(
    _query: CreateScheduleQuery, _context: McpToolContext
) -> CapabilityScheduleRow:
    return _CREATED_SCHEDULE


async def _manage_schedule(
    query: ManageScheduleQuery, _context: McpToolContext
) -> CapabilityScheduleActionRow:
    return CapabilityScheduleActionRow.model_validate(
        {**_SCHEDULE.model_dump(), "action": query.action}
    )


async def _memory_search(query: MemorySearchQuery, _context: McpToolContext) -> MemorySearchResult:
    return MemorySearchResult(
        query=query.query,
        results=(
            {
                "path": "rulings/test.md",
                "score": 0.92,
                "chunk": f"{query.query} (top {query.k})",
            },
        ),
    )


async def _memory_read(query: MemoryReadQuery, _context: McpToolContext) -> MemoryReadResult:
    content = f"# Note {query.path}\nhello"
    return MemoryReadResult(
        path=query.path, content=content, size_bytes=len(content.encode("utf-8"))
    )


async def _get_status(query: GetStatusQuery, _context: McpToolContext) -> AgentStatusRow:
    return AgentStatusRow(uuid="u-405", alias=405, label="Lead", status="idling")


async def _get_last_message(
    _query: GetLastMessageQuery, _context: McpToolContext
) -> AgentMessageRow:
    return AgentMessageRow(uuid="u-405", alias=405, label="Lead", text="ok")


async def _send_message(
    backend: CapabilityFake, query: SendMessageQuery, context: McpToolContext
) -> SendMessageResult:
    caller = await context.require_caller(query.caller)
    fields = query.model_dump(mode="json", exclude_defaults=True)
    fields["caller"] = caller
    backend.record_peer_call("send_message", fields)
    return SendMessageResult(uuid="u-405", alias=405, label="Lead", delivered=True, inbox_id=1)


async def _spawn_agent(
    backend: CapabilityFake, query: SpawnAgentQuery, context: McpToolContext
) -> SpawnAgentResult:
    caller = await context.require_caller(query.caller)
    fields = query.model_dump(mode="json", exclude_defaults=True)
    fields["caller"] = caller
    backend.record_peer_call("spawn_agent", fields)
    return SpawnAgentResult(
        alias=406,
        uuid="u-406",
        harness="antigravity" if query.harness is None else query.harness.value,
        model=query.model,
        machine="mini",
        fork_from=query.fork_from,
    )


async def _interrupt_agent(
    backend: CapabilityFake, query: InterruptAgentQuery, _context: McpToolContext
) -> InterruptAgentResult:
    backend.record_peer_call(
        "interrupt_agent", query.model_dump(mode="json", exclude_defaults=True)
    )
    return InterruptAgentResult(uuid="u-405", alias=405, label="Lead", interrupted=True, inbox_id=1)


async def _list_machines(_query: ListMachinesQuery, _context: McpToolContext) -> HostListResult:
    return HostListResult(
        machines=(
            HostRow(
                name="mac-mini",
                status="online",
                local=True,
                harnesses=("meiva", "codex"),
            ),
        )
    )


def capability_tools(backend: CapabilityFake) -> tuple[McpTool, ...]:
    return (
        McpTool.bind(
            "list_agents",
            "Fixture directory",
            AgentDirectoryQuery,
            AgentDirectoryPage[int],
            backend.directory_reply,
        ),
        McpTool.bind(
            "get_status",
            "Fixture status",
            GetStatusQuery,
            AgentStatusRow,
            _get_status,
        ),
        McpTool.bind(
            "get_last_message",
            "Fixture last message",
            GetLastMessageQuery,
            AgentMessageRow,
            _get_last_message,
        ),
        McpTool.bind(
            "list_machines",
            "Fixture machines",
            ListMachinesQuery,
            HostListResult,
            _list_machines,
        ),
        McpTool.bind(
            "send_message",
            "Fixture agent-to-agent message send",
            SendMessageQuery,
            SendMessageResult,
            lambda query, context: _send_message(backend, query, context),
        ),
        McpTool.bind(
            "spawn_agent",
            "Fixture spawn",
            SpawnAgentQuery,
            SpawnAgentResult,
            lambda query, context: _spawn_agent(backend, query, context),
        ),
        McpTool.bind(
            "interrupt_agent",
            "Fixture interrupt",
            InterruptAgentQuery,
            InterruptAgentResult,
            lambda query, context: _interrupt_agent(backend, query, context),
        ),
        McpTool.bind(
            "list_schedules",
            "Fixture list",
            ListSchedulesQuery,
            ScheduleListResult,
            _list_schedules,
        ),
        McpTool.bind(
            "get_schedule",
            "Fixture get",
            GetScheduleQuery,
            CapabilityScheduleRow,
            _get_schedule,
        ),
        McpTool.bind(
            "create_schedule",
            "Fixture create",
            CreateScheduleQuery,
            CapabilityScheduleRow,
            _create_schedule,
        ),
        McpTool.bind(
            "manage_schedule",
            "Fixture manage",
            ManageScheduleQuery,
            CapabilityScheduleActionRow,
            _manage_schedule,
        ),
        McpTool.bind(
            "memory_search",
            "Fixture search",
            MemorySearchQuery,
            MemorySearchResult,
            _memory_search,
        ),
        McpTool.bind(
            "memory_read",
            "Fixture read",
            MemoryReadQuery,
            MemoryReadResult,
            _memory_read,
        ),
    )
