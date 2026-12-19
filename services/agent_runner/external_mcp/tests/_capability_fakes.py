"""Shared-contract MCP tools over the external-MCP unit-test fake backend."""

from __future__ import annotations

from typing import Protocol

from base.api_contracts.agent_roster import AgentDirectoryPage, AgentDirectoryQuery
from base.api_contracts.memory_search import (
    MemoryReadQuery,
    MemoryReadResult,
    MemorySearchQuery,
    MemorySearchResult,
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
    schedules: dict[int, dict[str, object]]
    next_schedule_id: int

    async def directory_reply(
        self, query: AgentDirectoryQuery, context: McpToolContext
    ) -> AgentDirectoryPage[int]: ...


def schedule_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": 1,
        "name": "nightly-audit",
        "description": None,
        "trigger_kind": "cron",
        "target_agent_uuid": None,
        "target_alias": None,
        "creator_agent_uuid": None,
        "creator_alias": None,
        "message": None,
        "run_at": None,
        "cron_expr": None,
        "interval_seconds": None,
        "timezone": "UTC",
        "timeout_seconds": 600,
        "next_launch_at": None,
        "enabled": True,
        "status": "scheduled",
        "last_error": None,
        "machine": "mini",
        "created_at": None,
        "updated_at": None,
        "source": "machine",
        "read_only": False,
    }
    row.update(overrides)
    return row


def capability_tools(backend: CapabilityFake) -> tuple[McpTool, ...]:
    async def list_schedules(
        _query: ListSchedulesQuery, _context: McpToolContext
    ) -> ScheduleListResult:
        return ScheduleListResult(
            schedules=tuple(
                CapabilityScheduleRow.model_validate(row) for row in backend.schedules.values()
            )
        )

    async def get_schedule(
        query: GetScheduleQuery, _context: McpToolContext
    ) -> CapabilityScheduleRow:
        row = backend.schedules.get(query.schedule_id)
        if row is None:
            raise LookupError(f"Unknown schedule {query.schedule_id}")
        return CapabilityScheduleRow.model_validate(row)

    async def create_schedule(
        query: CreateScheduleQuery, context: McpToolContext
    ) -> CapabilityScheduleRow:
        external = (
            None
            if "caller" not in query.model_fields_set
            else await context.require_caller(query.caller)
        )
        schedule_id = backend.next_schedule_id
        backend.next_schedule_id += 1
        row = schedule_row(
            id=schedule_id,
            name=query.name,
            description=query.description,
            trigger_kind=query.trigger_kind,
            target_agent_uuid=(
                str(query.target_agent) if isinstance(query.target_agent, str) else None
            ),
            target_alias=query.target_agent if isinstance(query.target_agent, int) else None,
            creator_agent_uuid=external,
            message=query.message,
            run_at=query.run_at,
            cron_expr=query.cron_expr,
            interval_seconds=query.interval_seconds,
            timezone=query.timezone or "UTC",
            timeout_seconds=query.timeout_seconds,
            enabled=query.enabled,
            status="scheduled" if query.enabled else "stopped",
        )
        backend.schedules[schedule_id] = row
        return CapabilityScheduleRow.model_validate(row)

    async def manage_schedule(
        query: ManageScheduleQuery, _context: McpToolContext
    ) -> CapabilityScheduleActionRow:
        row = backend.schedules.get(query.schedule_id)
        if row is None:
            raise LookupError(f"Unknown schedule {query.schedule_id}")
        updated = dict(row)
        if query.action == "disable":
            updated.update({"enabled": False, "status": "stopped"})
        elif query.action == "enable":
            updated.update({"enabled": True, "status": "scheduled"})
        elif query.action == "cancel":
            updated.update({"enabled": False, "status": "cancelled"})
        backend.schedules[query.schedule_id] = updated
        return CapabilityScheduleActionRow.model_validate({**updated, "action": query.action})

    async def memory_search(
        query: MemorySearchQuery, _context: McpToolContext
    ) -> MemorySearchResult:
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

    async def memory_read(query: MemoryReadQuery, _context: McpToolContext) -> MemoryReadResult:
        content = f"# Note {query.path}\nhello"
        return MemoryReadResult(
            path=query.path, content=content, size_bytes=len(content.encode("utf-8"))
        )

    return (
        McpTool.bind(
            "list_agents",
            "Fixture directory",
            AgentDirectoryQuery,
            AgentDirectoryPage[int],
            backend.directory_reply,
        ),
        McpTool.bind(
            "list_schedules",
            "Fixture list",
            ListSchedulesQuery,
            ScheduleListResult,
            list_schedules,
        ),
        McpTool.bind(
            "get_schedule",
            "Fixture get",
            GetScheduleQuery,
            CapabilityScheduleRow,
            get_schedule,
        ),
        McpTool.bind(
            "create_schedule",
            "Fixture create",
            CreateScheduleQuery,
            CapabilityScheduleRow,
            create_schedule,
        ),
        McpTool.bind(
            "manage_schedule",
            "Fixture manage",
            ManageScheduleQuery,
            CapabilityScheduleActionRow,
            manage_schedule,
        ),
        McpTool.bind(
            "memory_search",
            "Fixture search",
            MemorySearchQuery,
            MemorySearchResult,
            memory_search,
        ),
        McpTool.bind(
            "memory_read",
            "Fixture read",
            MemoryReadQuery,
            MemoryReadResult,
            memory_read,
        ),
    )
