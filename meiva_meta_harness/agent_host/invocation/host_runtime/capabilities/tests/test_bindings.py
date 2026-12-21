"""The capability operation table, its transport mounts and strict MCP contracts."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import UnionType
from typing import TypeAliasType, cast, get_args

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.ask import parse_ask_items
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.user_delivery import parse_set_steps
from base.api_contracts.host.host_capability_wire import (
    HOST_SDK_FRAME_LIMIT,
    HOST_SDK_READ_LIMIT,
    SDK_DEFAULT_TIMEOUT_SECONDS,
    SDK_RESTART_TIMEOUT_SECONDS,
    SDK_SLOW_TIMEOUT_SECONDS,
    CreateSchedule,
    ManageSchedule,
    ReserveScheduleCall,
    SdkWire,
    SearchMemory,
    SendFromSchedule,
)
from base.api_contracts.host.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    GetLastMessageQuery,
    GetStatusQuery,
    HostListResult,
    InterruptAgentQuery,
    InterruptAgentResult,
    ListMachinesQuery,
    SendMessageQuery,
    SendMessageResult,
    SpawnAgentQuery,
    SpawnAgentResult,
)
from base.api_contracts.host.schedule_capability import (
    CreateScheduleQuery,
    GetScheduleQuery,
    ListSchedulesQuery,
    ManageScheduleQuery,
)
from base.api_contracts.host.self_capability import (
    AskQuestionsResult,
    CloseQuestionResult,
    DisplayToUserResult,
    InboxAckResult,
    InboxPageResult,
    OpenQuestionsResult,
    RegisterAgentResult,
    SetLabelResult,
    StepsResult,
)
from base.api_contracts.memory_search import MemoryReadQuery, MemorySearchQuery
from meiva.support.host_sdk import (
    AskUser,
    CloseUserQuestion,
    HostSDKRequest,
    IdentifyCaller,
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
    SendToAgent,
    SetSteps,
    SpawnAgent,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities import sdk_routes
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    AgentSdkBinding,
    McpBinding,
    OperationBinding,
    OperationTable,
    local_mcp_tools,
    mcp_tools,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.decisions import (
    ScheduleSpec,
    schedule_spec,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.service import (
    ExternalCaller,
    HostCapabilityService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.bindings import (
    USER_BINDINGS,
)
from meiva_meta_harness.browser_http.external_mcp.protocol import McpTool, McpToolContext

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
        "send_message",
        "spawn_agent",
        "interrupt_agent",
        "create_schedule",
        "manage_schedule",
        "list_schedules",
        "get_schedule",
        "schedule_reserve",
        "schedule_send",
        "memory_search",
        "memory_read",
        "born_chain",
        "identity",
        "register_agent",
        "set_label",
        "get_inbox",
        "ack_inbox",
        "display_to_user",
        "ask",
        "close_question",
        "list_open_questions",
        "set_steps",
        "shell_allocate",
        "shell_renew",
        "shell_release",
        "shell_list",
        "shell_complete_background",
        "self_restart",
        "self_timeline",
    ] + [operation.key for operation in USER_BINDINGS]
    assert len(set(keys)) == len(keys)


def test_operation_rows_bind_sdk_and_mcp_transports() -> None:
    by_key = {operation.key: operation for operation in OPERATIONS}
    both = {
        "list_agents",
        "get_status",
        "get_last_message",
        "send_message",
        "spawn_agent",
        "interrupt_agent",
        "create_schedule",
        "manage_schedule",
        "list_schedules",
        "get_schedule",
        "memory_search",
        "ask",
        "close_question",
        "set_steps",
    }
    assert {key for key, row in by_key.items() if row.sdk and row.mcp} == both
    assert {key for key, row in by_key.items() if row.sdk and not row.mcp} == {
        "born_chain",
        "schedule_reserve",
        "schedule_send",
        "identity",
        "shell_allocate",
        "shell_renew",
        "shell_release",
        "shell_list",
        "shell_complete_background",
        "self_restart",
        "self_timeline",
    }
    assert {key for key, row in by_key.items() if row.mcp and not row.sdk} == {
        "memory_read",
        "list_machines",
        "register_agent",
        "set_label",
        "get_inbox",
        "ack_inbox",
        "display_to_user",
        "list_open_questions",
    }


def test_peer_rows_use_agent_grants_and_schedule_rows_the_process_principal() -> None:
    by_key = {operation.key: operation for operation in OPERATIONS}
    assert by_key["list_machines"].sdk is None and by_key["list_machines"].mcp is not None
    for key, request, grant, recheck in (
        ("get_status", ReadAgentStatus(target=ROOT), "agents.get_status", True),
        ("get_last_message", ReadAgentLastMessage(target=ROOT), "agents.get_last_message", True),
        (
            "send_message",
            SendToAgent(target=ROOT, operation_key="op", content="hi"),
            "agents.send_message",
            False,
        ),
        ("spawn_agent", SpawnAgent(model="m", label="worker"), "agents.spawn", False),
        (
            "interrupt_agent",
            InterruptAgent(target=ROOT, message="stop"),
            "agents.interrupt",
            False,
        ),
        ("identity", IdentifyCaller(), ("self.AGENT_ID", "self.AGENT_UUID"), False),
        (
            "ask",
            AskUser(body=parse_ask_items([{"title": "q"}]), operation_key="k"),
            "ui.ask",
            False,
        ),
        (
            "close_question",
            CloseUserQuestion(id=1),
            "ui.close_question",
            False,
        ),
        (
            "set_steps",
            SetSteps(
                goal="g",
                steps=parse_set_steps("g", [{"title": "t", "status": "pending"}]).steps,
            ),
            "ui.set_steps",
            False,
        ),
    ):
        binding = by_key[key].sdk
        assert binding is not None
        assert binding.principal == "agent"
        assert binding.grant(request) == grant
        assert binding.recheck_active is recheck
        assert binding.grant_before_service is True
    for key in ("schedule_reserve", "schedule_send"):
        operation = by_key[key]
        binding = operation.sdk
        assert binding is not None and binding.principal == "schedule_process"
        assert operation.mcp is None


def test_identity_row_does_not_require_the_capability_service() -> None:
    by_key = {operation.key: operation for operation in OPERATIONS}
    identity = by_key["identity"].sdk
    assert isinstance(identity, AgentSdkBinding)
    assert identity.service_required is False
    for key in ("ask", "close_question", "set_steps"):
        binding = by_key[key].sdk
        assert isinstance(binding, AgentSdkBinding)
        assert binding.service_required is True


def test_sdk_routes_mount_the_operation_rows() -> None:
    sdk_rows = {
        operation.sdk.request: operation for operation in OPERATIONS if operation.sdk is not None
    }
    assert sdk_rows == sdk_routes.SDK_BINDINGS
    for request, operation in sdk_rows.items():
        assert sdk_routes.SDK_BINDINGS[request] is operation
        binding = operation.sdk
        assert binding is not None


def _union_members(alias: object) -> set[type[BaseModel]]:
    if isinstance(alias, TypeAliasType):
        return _union_members(alias.__value__)
    if isinstance(alias, UnionType):
        members: set[type[BaseModel]] = set()
        for argument in get_args(alias):
            members.update(_union_members(argument))
        return members
    assert isinstance(alias, type) and issubclass(alias, BaseModel)
    return {alias}


_READ_SDK_KEYS = frozenset(
    {
        "list_agents",
        "get_last_message",
        "list_schedules",
        "get_schedule",
        "memory_search",
        "born_chain",
        "shell_list",
        "self_timeline",
    }
)
_SLOW_SDK_KEYS = frozenset({"interrupt_agent", "spawn_agent", "manage_schedule"})


def _expected_sdk_limits(key: str) -> tuple[float, int]:
    if key in _READ_SDK_KEYS:
        return SDK_SLOW_TIMEOUT_SECONDS, HOST_SDK_READ_LIMIT
    if key in _SLOW_SDK_KEYS:
        return SDK_SLOW_TIMEOUT_SECONDS, HOST_SDK_FRAME_LIMIT
    if key == "self_restart":
        return SDK_RESTART_TIMEOUT_SECONDS, HOST_SDK_FRAME_LIMIT
    return SDK_DEFAULT_TIMEOUT_SECONDS, HOST_SDK_FRAME_LIMIT


def test_every_sdk_binding_request_is_in_the_client_union_and_declares_its_limits() -> None:
    union = _union_members(HostSDKRequest)
    seen: set[type[BaseModel]] = set()
    for operation in OPERATIONS:
        binding = operation.sdk
        if binding is None:
            continue
        request_type = binding.request
        assert request_type in union, operation.key
        assert request_type not in seen, operation.key
        seen.add(request_type)
        assert issubclass(request_type, SdkWire)
        assert (
            request_type.sdk_timeout_seconds,
            request_type.sdk_read_limit_bytes,
        ) == _expected_sdk_limits(operation.key), operation.key
    assert seen == sdk_routes.SDK_BINDINGS.keys()
    memory = SearchMemory(query="CI", purpose="search", deadline_seconds=2.5)
    assert memory.sdk_timeout() == 5.5
    assert memory.sdk_read_limit() == HOST_SDK_READ_LIMIT
    assert SearchMemory(query="CI", purpose="search").sdk_timeout() == SDK_SLOW_TIMEOUT_SECONDS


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
        "send_message",
        "spawn_agent",
        "interrupt_agent",
        "create_schedule",
        "manage_schedule",
        "list_schedules",
        "get_schedule",
        "memory_search",
        "memory_read",
        "register_agent",
        "set_label",
        "get_inbox",
        "ack_inbox",
        "display_to_user",
        "ask",
        "close_question",
        "list_open_questions",
        "set_steps",
    }
    for descriptor in descriptors.values():
        input_schema = _OBJ.validate_python(descriptor["inputSchema"])
        assert input_schema["additionalProperties"] is False
        assert "outputSchema" in descriptor


def test_mcp_shared_contracts_and_create_caller_schema(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    descriptors = {tool.name: tool.descriptor for tool in mcp_tools(host.service)}
    bound = OPERATIONS.mcp_bindings()
    for key, result in (
        ("get_status", AgentStatusRow),
        ("get_last_message", AgentMessageRow),
        ("list_machines", HostListResult),
        ("send_message", SendMessageResult),
        ("spawn_agent", SpawnAgentResult),
        ("interrupt_agent", InterruptAgentResult),
        ("register_agent", RegisterAgentResult),
        ("set_label", SetLabelResult),
        ("get_inbox", InboxPageResult),
        ("ack_inbox", InboxAckResult),
        ("display_to_user", DisplayToUserResult),
        ("ask", AskQuestionsResult),
        ("close_question", CloseQuestionResult),
        ("list_open_questions", OpenQuestionsResult),
        ("set_steps", StepsResult),
    ):
        assert bound[key][1].result is result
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
    assert "ask the user" in str(caller["description"])
    assert "register_agent" not in str(caller["description"])


def test_register_agent_description_matches_user_provisioning(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    descriptors = {tool.name: tool.descriptor for tool in mcp_tools(host.service)}
    description = str(descriptors["register_agent"]["description"])
    assert "user provisions" in description
    assert "Register a new" not in description


def test_mcp_send_message_exposes_the_delivery_choice_schema(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    descriptors = {tool.name: tool.descriptor for tool in mcp_tools(host.service)}
    schema = _OBJ.validate_python(descriptors["send_message"]["inputSchema"])
    properties = _OBJ.validate_python(schema["properties"])
    assert "delivery" in properties
    defs = _OBJ.validate_python(schema["$defs"])
    assert _OBJ.validate_python(defs["InboxDelivery"])["enum"] == ["steer", "queue"]


def test_mcp_spawn_result_schema_constrains_harness_and_model(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    descriptors = {tool.name: tool.descriptor for tool in mcp_tools(host.service)}
    schema = _OBJ.validate_python(descriptors["spawn_agent"]["outputSchema"])
    defs = _OBJ.validate_python(schema["$defs"])
    assert _OBJ.validate_python(defs["Harness"])["enum"] == [
        "meiva",
        "claude_code",
        "codex",
        "antigravity",
    ]
    assert _OBJ.validate_python(defs["SpawnModel"])["pattern"] == r"\S"


def test_mcp_caller_rules_match_the_generated_schemas() -> None:
    expected = {
        "list_agents": "none",
        "get_status": "none",
        "get_last_message": "none",
        "list_machines": "none",
        "send_message": "required",
        "spawn_agent": "required",
        "interrupt_agent": "none",
        "create_schedule": "optional",
        "manage_schedule": "none",
        "list_schedules": "none",
        "get_schedule": "none",
        "memory_search": "none",
        "memory_read": "none",
        "register_agent": "none",
        "set_label": "required",
        "get_inbox": "required",
        "ack_inbox": "required",
        "display_to_user": "required",
        "ask": "required",
        "close_question": "required",
        "list_open_questions": "required",
        "set_steps": "required",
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


def test_operation_table_rejects_mcp_caller_rule_drift() -> None:
    async def never(
        _service: HostCapabilityService, _query: BaseModel, _caller: ExternalCaller
    ) -> BaseModel:
        raise AssertionError("a drifted binding must not dispatch")

    drifted = (
        (McpBinding(GetStatusQuery, AgentStatusRow, never, caller="required"), "requires a caller"),
        (McpBinding(SendMessageQuery, AgentStatusRow, never, caller="none"), "takes no caller"),
        (
            McpBinding(CreateScheduleQuery, AgentStatusRow, never, caller="required"),
            "requires a caller",
        ),
        (
            McpBinding(SendMessageQuery, AgentStatusRow, never, caller="optional"),
            "non-required caller",
        ),
    )
    for binding, message in drifted:
        with pytest.raises(ValueError, match=message):
            _ = OperationTable((OperationBinding(key="drift", description="drift", mcp=binding),))


def test_local_mcp_registry_excludes_cloud_inbox_tools(tmp_path: Path) -> None:
    host = capability_host(tmp_path)

    async def claim(_args: object, _context: McpToolContext) -> dict[str, object]:
        return {}

    claim_tool = McpTool("claim_identity", {"name": "claim_identity"}, claim)
    local_names = {tool.name for tool in local_mcp_tools(host.service, claim_tool)}
    cloud_names = {tool.name for tool in mcp_tools(host.service)}
    assert {"claim_identity", "display_to_user", "send_message"}.issubset(local_names)
    assert local_names.isdisjoint({"get_inbox", "ack_inbox"})
    assert {"get_inbox", "ack_inbox", "display_to_user", "send_message"}.issubset(cloud_names)
    assert "claim_identity" not in cloud_names


async def test_mcp_tools_enforce_the_row_caller_rule_before_dispatch(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    tools = {tool.name: tool for tool in mcp_tools(host.service)}
    seen: list[str] = []

    async def refuse(raw: str) -> str:
        seen.append(raw)
        raise ValueError("caller refused")

    context = McpToolContext(principal=None, require_caller=refuse)
    status = await tools["get_status"].call({"agent": 405}, context)
    assert status["status"] == "idling"
    assert seen == []
    with pytest.raises(ValueError, match="caller refused"):
        _ = await tools["send_message"].call(
            {"caller": str(ROOT), "to": 405, "content": "hi"}, context
        )
    assert seen == [str(ROOT)]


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
        (SendMessageQuery, {}),
        (SendMessageQuery, {"to": 405, "content": "hi"}),
        (SendMessageQuery, {"caller": "", "to": 405, "content": "hi"}),
        (SendMessageQuery, {"caller": None, "to": 405, "content": "hi"}),
        (SendMessageQuery, {"caller": ROOT, "to": 405}),
        (SendMessageQuery, {"caller": ROOT, "to": "   ", "content": "hi"}),
        (SendMessageQuery, {"caller": ROOT, "to": True, "content": "hi"}),
        (SendMessageQuery, {"caller": ROOT, "to": 0, "content": "hi"}),
        (SendMessageQuery, {"caller": ROOT, "to": 2**63, "content": "hi"}),
        (SendMessageQuery, {"caller": ROOT, "to": 405.0, "content": "hi"}),
        (SendMessageQuery, {"caller": ROOT, "to": 405, "content": ""}),
        (SendMessageQuery, {"caller": ROOT, "to": 405, "content": "   "}),
        (SendMessageQuery, {"caller": ROOT, "to": 405, "content": "hi", "operation_key": 1}),
        (SendMessageQuery, {"caller": ROOT, "to": 405, "content": "hi", "delivery": "later"}),
        (SendMessageQuery, {"caller": ROOT, "to": 405, "content": "hi", "extra": True}),
        (SpawnAgentQuery, {}),
        (SpawnAgentQuery, {"model": "m"}),
        (SpawnAgentQuery, {"caller": "", "model": "m"}),
        (SpawnAgentQuery, {"caller": ROOT}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "   "}),
        (SpawnAgentQuery, {"caller": ROOT, "model": 1}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "harness": "bogus"}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "harness": 3}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "prompt": ""}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "prompt": "x" * 16_385}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "label": ""}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "label": "x" * 257}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "reasoning_effort": 1}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "machine": 1}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "display_to_user": "false"}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "extra": True}),
        (InterruptAgentQuery, {}),
        (InterruptAgentQuery, {"agent": "   "}),
        (InterruptAgentQuery, {"agent": True}),
        (InterruptAgentQuery, {"agent": 405, "message": 1}),
        (InterruptAgentQuery, {"agent": 405, "operation_key": 1}),
        (InterruptAgentQuery, {"agent": 405, "extra": True}),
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
        | SendMessageQuery
        | SpawnAgentQuery
        | InterruptAgentQuery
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
    sent = SendMessageQuery.model_validate({"caller": "u-1", "to": " 405 ", "content": " hi "})
    assert (sent.caller, sent.to, sent.content, sent.delivery) == ("u-1", "405", " hi ", None)
    queued = SendMessageQuery.model_validate(
        {"caller": "u-1", "to": 405, "content": "hi", "delivery": "queue"}
    )
    assert queued.delivery is InboxDelivery.QUEUE
    with pytest.raises(ValidationError):
        _ = SendMessageQuery.model_validate(
            {"caller": "u-1", "to": 405, "content": "hi", "delivery": 1}
        )
    spawned = SpawnAgentQuery.model_validate(
        {
            "caller": "u-1",
            "model": "m",
            "label": "  worker  ",
            "harness": "codex",
            "display_to_user": True,
        }
    )
    assert spawned.harness is Harness.CODEX
    assert spawned.label == "worker"
    interrupted = InterruptAgentQuery.model_validate({"agent": 405, "message": "  "})
    assert interrupted.message == "  "


def test_mcp_schedule_run_at_requires_an_aware_one_shot() -> None:
    base: dict[str, object] = {"name": "ping", "trigger_kind": "at", "message": "tick"}
    run_at = "2026-12-18T09:00:00+00:00"
    for bad_run_at in ("yesterday", "2026-12-18T09:00:00"):
        with pytest.raises(ValidationError):
            _ = CreateScheduleQuery.model_validate(
                {**base, "target_agent": 405, "run_at": bad_run_at}
            )
    for recurring in (
        {"trigger_kind": "cron", "cron_expr": "0 * * * *"},
        {"trigger_kind": "every", "interval_seconds": 60},
    ):
        with pytest.raises(ValidationError, match="only supported"):
            _ = CreateScheduleQuery.model_validate(
                {**base, **recurring, "target_agent": 405, "run_at": run_at}
            )


def test_schedule_sdk_and_mcp_request_contracts_have_field_parity() -> None:
    create_renames = {"target": "target_agent"}
    sdk_create = set(CreateSchedule.model_fields) - {"action"}
    mcp_create = set(CreateScheduleQuery.model_fields) - {"caller"}
    assert {create_renames.get(name, name) for name in sdk_create} == mcp_create
    assert CreateScheduleQuery.model_fields["target_agent"].is_required()
    assert not CreateSchedule.model_fields["target"].is_required()
    sdk_properties = CreateSchedule.model_json_schema()["properties"]
    mcp_properties = CreateScheduleQuery.model_json_schema()["properties"]
    for sdk_name in sdk_create - {"target", "run_at"}:
        mcp_name = create_renames.get(sdk_name, sdk_name)
        sdk_field = CreateSchedule.model_fields[sdk_name]
        mcp_field = CreateScheduleQuery.model_fields[mcp_name]
        assert sdk_field.is_required() == mcp_field.is_required(), (sdk_name, mcp_name)
        assert sdk_properties[sdk_name] == mcp_properties[mcp_name], sdk_name
        if not sdk_field.is_required():
            assert cast(object, sdk_field.default) == cast(object, mcp_field.default), (
                sdk_name,
                mcp_name,
            )

    sdk_manage = set(ManageSchedule.model_fields) - {"action"}
    mcp_manage = set(ManageScheduleQuery.model_fields)
    assert {("action" if name == "operation" else name) for name in sdk_manage} == mcp_manage
    assert (
        ManageSchedule.model_fields["operation"].annotation
        is ManageScheduleQuery.model_fields["action"].annotation
    )
    assert (
        ManageSchedule.model_fields["schedule_id"].annotation
        is ManageScheduleQuery.model_fields["schedule_id"].annotation
    )

    run_at = "2026-12-18T09:00:00+00:00"
    base: dict[str, object] = {
        "name": "ping",
        "trigger_kind": "at",
        "message": "tick",
    }
    sdk_request = CreateSchedule.model_validate(
        {
            **base,
            "target": 405,
            "run_at": datetime(2026, 12, 18, 9, 0, tzinfo=UTC),
        }
    )
    mcp_query = CreateScheduleQuery.model_validate({**base, "target_agent": 405, "run_at": run_at})
    assert schedule_spec(sdk_request) == ScheduleSpec(
        name=mcp_query.name,
        trigger_kind=mcp_query.trigger_kind,
        message=mcp_query.message,
        target=mcp_query.target_agent,
        run_at=run_at,
        cron_expr=mcp_query.cron_expr,
        interval_seconds=mcp_query.interval_seconds,
        timezone=mcp_query.timezone,
        timeout_seconds=mcp_query.timeout_seconds,
        description=mcp_query.description,
        enabled=mcp_query.enabled,
    )
    with pytest.raises(ValidationError):
        _ = CreateSchedule.model_validate(
            {
                **base,
                "target": 405,
                "run_at": datetime.fromisoformat("2026-12-18T09:00:00"),
            }
        )
    with pytest.raises(ValidationError):
        _ = CreateScheduleQuery.model_validate(
            {**base, "target_agent": 305, "run_at": "2026-12-18T09:00:00"}
        )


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
        (SendToAgent, {"action": "send", "target": True, "operation_key": "k", "content": "x"}),
        (SendToAgent, {"action": "send", "target": "405", "operation_key": "k", "content": "x"}),
        (SendToAgent, {"action": "send", "target": 405, "operation_key": "k"}),
        (SendToAgent, {"action": "send", "target": 405, "content": "x"}),
        (
            SendToAgent,
            {
                "action": "send",
                "target": 405,
                "operation_key": "k",
                "content": "x",
                "delivery": "later",
            },
        ),
        (
            SendToAgent,
            {
                "action": "send",
                "target": 405,
                "operation_key": "k",
                "content": "x",
                "delivery": 1,
            },
        ),
        (
            SendToAgent,
            {"action": "send", "target": 405, "operation_key": "k", "content": "x", "extra": True},
        ),
        (SpawnAgent, {"action": "spawn"}),
        (SpawnAgent, {"action": "spawn", "model": "   ", "label": "worker"}),
        (SpawnAgent, {"action": "spawn", "model": "m"}),
        (SpawnAgent, {"action": "spawn", "model": "m", "label": None}),
        (SpawnAgent, {"action": "spawn", "model": "m", "label": ""}),
        (SpawnAgent, {"action": "spawn", "model": "m", "label": "   "}),
        (SpawnAgent, {"action": "spawn", "model": "m", "label": "a\nb"}),
        (SpawnAgent, {"action": "spawn", "model": "m", "label": "x" * 257}),
        (SpawnAgent, {"action": "spawn", "model": "m", "label": "worker", "harness": "bogus"}),
        (SpawnAgent, {"action": "spawn", "model": "m", "label": "worker", "prompt": ""}),
        (
            SpawnAgent,
            {"action": "spawn", "model": "m", "label": "worker", "display_to_user": "false"},
        ),
        (SpawnAgent, {"action": "spawn", "model": "m", "label": "worker", "extra": True}),
        (InterruptAgent, {"action": "agent_interrupt", "target": 405}),
        (InterruptAgent, {"action": "agent_interrupt", "target": 405, "message": "   "}),
        (InterruptAgent, {"action": "agent_interrupt", "target": True, "message": "stop"}),
        (
            InterruptAgent,
            {"action": "agent_interrupt", "target": 405, "message": "stop", "extra": True},
        ),
    ],
)
def test_sdk_peer_effect_requests_fail_fast_on_invalid_wire_arguments(
    model: type[SendToAgent | SpawnAgent | InterruptAgent], args: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        _ = model.model_validate(args)


def test_sdk_peer_effect_requests_keep_their_wire_shape() -> None:
    send = SendToAgent(target=405, operation_key="op-1", content="hi")
    spawn = SpawnAgent(model="m", label="worker", harness=Harness.CODEX)
    interrupt = InterruptAgent(target=405, message="stop")
    assert send.model_dump(mode="json") == {
        "action": "send",
        "target": 405,
        "operation_key": "op-1",
        "content": "hi",
        "delivery": None,
    }
    assert spawn.model_dump(mode="json") == {
        "action": "spawn",
        "prompt": None,
        "label": "worker",
        "harness": "codex",
        "model": "m",
        "reasoning_effort": None,
        "machine": None,
        "display_to_user": False,
    }
    assert interrupt.model_dump(mode="json") == {
        "action": "agent_interrupt",
        "target": 405,
        "message": "stop",
        "operation_key": None,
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
