"""The capability operation table, its transport mounts and strict MCP contracts."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from base.agents.incarnation.host_capability_wire import ReserveScheduleCall, SendFromSchedule
from base.agents.incarnation.host_sdk import (
    ReadAgentLastMessage,
    ReadAgentStatus,
)
from base.api_contracts.memory_search import MemoryReadQuery, MemorySearchQuery
from base.api_contracts.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    GetLastMessageQuery,
    GetStatusQuery,
    HostListResult,
    ListMachinesQuery,
)
from base.api_contracts.schedule_capability import (
    CreateScheduleQuery,
    GetScheduleQuery,
    ListSchedulesQuery,
    ManageScheduleQuery,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities import (
    sdk_routes,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    mcp_tools,
)

from .service_fixture import ROOT, capability_host

_OBJ = TypeAdapter(dict[str, object])
_STRS = TypeAdapter(list[str])


def test_operation_rows_cover_the_mounted_transports_once() -> None:
    keys = [operation.key for operation in OPERATIONS]
    assert keys == [
        "list_agents",
        "get_status",
        "get_last_message",
        "list_machines",
        "create_schedule",
        "manage_schedule",
        "list_schedules",
        "get_schedule",
        "schedule_reserve",
        "schedule_send",
        "memory_search",
        "memory_read",
        "born_chain",
    ]
    assert len(set(keys)) == len(keys)


def test_operation_rows_bind_sdk_and_mcp_transports() -> None:
    by_key = {operation.key: operation for operation in OPERATIONS}
    both = {
        "list_agents",
        "get_status",
        "get_last_message",
        "create_schedule",
        "manage_schedule",
        "list_schedules",
        "get_schedule",
        "memory_search",
    }
    assert {key for key, row in by_key.items() if row.sdk and row.mcp} == both
    assert {key for key, row in by_key.items() if row.sdk and not row.mcp} == {
        "born_chain",
        "schedule_reserve",
        "schedule_send",
    }
    assert {key for key, row in by_key.items() if row.mcp and not row.sdk} == {
        "memory_read",
        "list_machines",
    }


def test_peer_read_rows_use_agent_grants_and_schedule_rows_the_process_principal() -> None:
    by_key = {operation.key: operation for operation in OPERATIONS}
    assert by_key["list_machines"].sdk is None and by_key["list_machines"].mcp is not None
    for key, request, grant in (
        ("get_status", ReadAgentStatus(target=ROOT), "agents.get_status"),
        ("get_last_message", ReadAgentLastMessage(target=ROOT), "agents.get_last_message"),
    ):
        binding = by_key[key].sdk
        assert binding is not None
        assert binding.principal == "agent"
        assert binding.grant(request) == grant
        assert binding.recheck_active is True
        assert binding.grant_before_service is True
    for key in ("schedule_reserve", "schedule_send"):
        operation = by_key[key]
        binding = operation.sdk
        assert binding is not None and binding.principal == "schedule_process"
        assert operation.mcp is None


def test_sdk_routes_mount_the_operation_rows() -> None:
    sdk_rows = {
        operation.sdk.request: operation for operation in OPERATIONS if operation.sdk is not None
    }
    assert sdk_rows == sdk_routes.SDK_BINDINGS
    for request, operation in sdk_rows.items():
        assert sdk_routes.SDK_BINDINGS[request] is operation
        binding = operation.sdk
        assert binding is not None


def test_mcp_tools_mount_the_operation_rows(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    tools = {tool.name: tool for tool in mcp_tools(host.service)}
    mcp_rows = {operation.key: operation for operation in OPERATIONS if operation.mcp is not None}
    mounted = OPERATIONS.mcp_bindings()
    assert set(mounted) == set(mcp_rows)
    assert set(tools) == set(mcp_rows)
    for key, (bound_operation, binding) in mounted.items():
        operation = mcp_rows[key]
        assert bound_operation is operation
        assert binding is operation.mcp
        tool = tools[key]
        assert tool.descriptor["description"] == operation.description
        assert tool.descriptor["inputSchema"] == binding.query.model_json_schema()
        assert tool.descriptor["outputSchema"] == binding.result.model_json_schema(
            mode="serialization"
        )


def test_mcp_descriptors_use_the_shared_strict_contracts(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    descriptors = {tool.name: tool.descriptor for tool in mcp_tools(host.service)}
    assert set(descriptors) == {
        "list_agents",
        "get_status",
        "get_last_message",
        "list_machines",
        "create_schedule",
        "manage_schedule",
        "list_schedules",
        "get_schedule",
        "memory_search",
        "memory_read",
    }
    for descriptor in descriptors.values():
        input_schema = _OBJ.validate_python(descriptor["inputSchema"])
        assert input_schema["additionalProperties"] is False
        assert "outputSchema" in descriptor


def test_mcp_shared_contracts_and_create_caller_schema(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    descriptors = {tool.name: tool.descriptor for tool in mcp_tools(host.service)}
    bound = OPERATIONS.mcp_bindings()
    assert bound["get_status"][1].result is AgentStatusRow
    assert bound["get_last_message"][1].result is AgentMessageRow
    assert bound["list_machines"][1].result is HostListResult
    create_input = _OBJ.validate_python(descriptors["create_schedule"]["inputSchema"])
    assert set(_STRS.validate_python(create_input["required"])) >= {
        "name",
        "trigger_kind",
        "message",
        "target_agent",
    }
    assert set(_OBJ.validate_python(create_input["properties"])) >= {
        "caller",
        "target_agent",
        "run_at",
        "cron_expr",
        "interval_seconds",
        "timezone",
        "timeout_seconds",
        "description",
        "enabled",
    }
    caller = _OBJ.validate_python(_OBJ.validate_python(create_input["properties"])["caller"])
    assert caller["type"] == "string"
    assert caller["format"] == "uuid"
    assert "default" not in caller
    assert "register_agent" in str(caller["description"])


def test_mcp_caller_rules_match_the_generated_schemas() -> None:
    expected = {
        "list_agents": "none",
        "get_status": "none",
        "get_last_message": "none",
        "list_machines": "none",
        "create_schedule": "optional",
        "manage_schedule": "none",
        "list_schedules": "none",
        "get_schedule": "none",
        "memory_search": "none",
        "memory_read": "none",
    }
    assert {operation.key: operation.mcp.caller for operation in OPERATIONS if operation.mcp} == (
        expected
    )
    for operation, binding in OPERATIONS.mcp_bindings().values():
        schema = binding.query.model_json_schema()
        required = _STRS.validate_python(schema.get("required", []))
        properties = _OBJ.validate_python(schema.get("properties", {}))
        assert ("caller" in required) == (binding.caller == "required"), operation.key
        if binding.caller == "none":
            assert "caller" not in properties, operation.key


@pytest.mark.parametrize(
    ("model", "args"),
    [
        (CreateScheduleQuery, {"name": "n", "trigger_kind": "every", "message": "m"}),
        (
            CreateScheduleQuery,
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": 405,
                "interval_seconds": 60,
                "unknown": True,
            },
        ),
        (
            CreateScheduleQuery,
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": 405,
                "interval_seconds": 60,
                "caller": None,
            },
        ),
        (
            CreateScheduleQuery,
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": 405,
                "interval_seconds": 29,
            },
        ),
        (
            CreateScheduleQuery,
            {
                "name": "n",
                "trigger_kind": "at",
                "message": "m",
                "target_agent": 405,
                "run_at": "2026-12-18T09:00:00",
            },
        ),
        (
            CreateScheduleQuery,
            {
                "name": "n",
                "trigger_kind": "cron",
                "message": "m",
                "target_agent": 405,
            },
        ),
        (
            CreateScheduleQuery,
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": "   ",
                "interval_seconds": 60,
            },
        ),
        (
            CreateScheduleQuery,
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": True,
                "interval_seconds": 60,
            },
        ),
        (ListSchedulesQuery, {"caller": "u-1"}),
        (GetScheduleQuery, {"schedule_id": 0}),
        (GetScheduleQuery, {"schedule_id": "1"}),
        (ManageScheduleQuery, {"schedule_id": 1, "action": "pause"}),
        (MemorySearchQuery, {"query": "   "}),
        (MemorySearchQuery, {"query": "q", "k": 0}),
        (MemorySearchQuery, {"query": "q", "k": 51}),
        (MemorySearchQuery, {"query": "q", "k": True}),
        (MemoryReadQuery, {"path": "/etc/passwd"}),
        (MemoryReadQuery, {"path": "notes/../secret.md"}),
        (MemoryReadQuery, {"path": r"notes\secret.md"}),
        (MemoryReadQuery, {"path": "notes/a.md", "extra": 1}),
        (GetStatusQuery, {}),
        (GetStatusQuery, {"agent": "   "}),
        (GetStatusQuery, {"agent": True}),
        (GetStatusQuery, {"agent": 0}),
        (GetStatusQuery, {"agent": 2**63}),
        (GetStatusQuery, {"agent": None}),
        (GetStatusQuery, {"agent": 405.0}),
        (GetStatusQuery, {"agent": 405, "extra": True}),
        (GetLastMessageQuery, {}),
        (GetLastMessageQuery, {"agent": "   "}),
        (GetLastMessageQuery, {"agent": True}),
        (GetLastMessageQuery, {"agent": 405, "extra": True}),
        (ListMachinesQuery, {"agent": 405}),
        (ListMachinesQuery, {"extra": True}),
    ],
)
def test_mcp_queries_fail_fast_on_invalid_arguments(
    model: type[
        CreateScheduleQuery
        | GetScheduleQuery
        | ListSchedulesQuery
        | ManageScheduleQuery
        | MemorySearchQuery
        | MemoryReadQuery
        | GetStatusQuery
        | GetLastMessageQuery
        | ListMachinesQuery
    ],
    args: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        _ = model.model_validate(args)


def test_mcp_create_query_accepts_alias_text_uuid_and_optional_caller() -> None:
    base: dict[str, object] = {
        "name": "ping",
        "trigger_kind": "every",
        "message": "tick",
        "interval_seconds": 60,
    }
    alias = CreateScheduleQuery.model_validate({**base, "target_agent": " 405 "})
    assert alias.target_agent == "405" and "caller" not in alias.model_fields_set
    uuid = CreateScheduleQuery.model_validate(
        {
            **base,
            "target_agent": "01900000-0000-7000-8000-000000000001",
            "caller": "01900000-0000-7000-8000-000000000002",
        }
    )
    assert isinstance(uuid.target_agent, str) and uuid.caller is not None
    read = MemoryReadQuery.model_validate({"path": " notes/a.md "})
    assert read.path == "notes/a.md"
    status = GetStatusQuery.model_validate({"agent": " 405 "})
    assert status.agent == "405"
    last = GetLastMessageQuery.model_validate({"agent": "0190a000-0000-7000-8000-000000000001"})
    assert last.agent == "0190a000-0000-7000-8000-000000000001"
    assert ListMachinesQuery.model_validate({}).model_dump() == {}


@pytest.mark.parametrize(
    ("model", "args"),
    [
        (ReadAgentStatus, {"action": "agent_status", "target": "405"}),
        (ReadAgentStatus, {"action": "agent_status", "target": True}),
        (ReadAgentStatus, {"action": "agent_status", "target": 405, "extra": True}),
        (ReadAgentLastMessage, {"action": "agent_last_message"}),
        (ReadAgentLastMessage, {"action": "agent_last_message", "target": 0}),
    ],
)
def test_sdk_peer_read_requests_fail_fast_on_invalid_wire_arguments(
    model: type[ReadAgentStatus | ReadAgentLastMessage], args: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        _ = model.model_validate(args)


def test_sdk_peer_read_requests_keep_their_wire_shape() -> None:
    status = ReadAgentStatus.model_validate({"action": "agent_status", "target": 405})
    last = ReadAgentLastMessage.model_validate({"action": "agent_last_message", "target": ROOT})
    assert status.model_dump(mode="json") == {"action": "agent_status", "target": 405}
    assert isinstance(status.target, int)
    assert last.model_dump(mode="json") == {
        "action": "agent_last_message",
        "target": str(ROOT),
    }


@pytest.mark.parametrize(
    ("model", "args"),
    [
        (ReserveScheduleCall, {"target": "405"}),
        (ReserveScheduleCall, {"target": True}),
        (ReserveScheduleCall, {"target": 405, "extra": True}),
        (SendFromSchedule, {"target": 405, "ordinal": 0, "content": "tick"}),
        (SendFromSchedule, {"target": 405, "ordinal": 1}),
        (SendFromSchedule, {"target": 405, "ordinal": 1, "content": 2}),
        (SendFromSchedule, {"target": 405, "ordinal": 1, "content": "tick", "extra": True}),
    ],
)
def test_schedule_process_requests_fail_fast_on_invalid_wire_arguments(
    model: type[ReserveScheduleCall | SendFromSchedule], args: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        _ = model.model_validate(args)


def test_schedule_process_requests_keep_their_wire_shape() -> None:
    reserve = ReserveScheduleCall.model_validate({"target": 405})
    send = SendFromSchedule.model_validate({"target": 405, "ordinal": 1, "content": "tick"})
    assert reserve.model_dump(mode="json") == {"action": "schedule_reserve", "target": 405}
    assert send.model_dump(mode="json") == {
        "action": "schedule_send",
        "target": 405,
        "ordinal": 1,
        "content": "tick",
    }
