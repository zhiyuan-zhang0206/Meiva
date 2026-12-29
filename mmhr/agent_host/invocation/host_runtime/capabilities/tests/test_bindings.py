"""The capability operation table, its transport mounts and strict MCP contracts."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.host.capabilities.agent.peer_capability import (
    AgentStatusRow,
    GetLastMessageQuery,
    GetStatusQuery,
    InterruptAgentQuery,
    ListMachinesQuery,
    SendMessageQuery,
    SpawnAgentQuery,
)
from base.api_contracts.host.capabilities.host_capability_wire import (
    CreateSchedule,
    ManageSchedule,
    SendFromSchedule,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.peers import (
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import (
    SendToAgent,
    SpawnAgent,
)
from base.api_contracts.host.capabilities.memory_search import MemoryReadQuery, MemorySearchQuery
from base.api_contracts.host.capabilities.schedule_capability import (
    CreateLocalScheduleQuery,
    CreateScheduleQuery,
    GetScheduleQuery,
    ListSchedulesQuery,
    ManageScheduleQuery,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from mmhr.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    AgentSdkBinding,
    McpBinding,
    OperationBinding,
    OperationTable,
    local_mcp_tools,
    mcp_tools,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.schedules.decisions import (
    ScheduleSpec,
    schedule_spec,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.service import (
    ExternalCaller,
    HostCapabilityService,
)
from mmhr.browser_http.external_mcp.protocol import McpTool, McpToolContext

from .service_fixture import ROOT, capability_host

_OBJ = TypeAdapter(dict[str, object])


def test_identity_row_does_not_require_the_capability_service() -> None:
    by_key = {operation.key: operation for operation in OPERATIONS}
    identity = by_key["identity"].sdk
    assert isinstance(identity, AgentSdkBinding)
    assert identity.service_required is False
    for key in ("ask", "close_question", "set_steps"):
        binding = by_key[key].sdk
        assert isinstance(binding, AgentSdkBinding)
        assert binding.service_required is True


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
        "claim_alias",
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


def test_only_the_local_mcp_registry_claims_identities(tmp_path: Path) -> None:
    host = capability_host(tmp_path)

    async def claim(_args: object, _context: McpToolContext) -> dict[str, object]:
        return {}

    claim_tool = McpTool("claim_identity", {"name": "claim_identity"}, claim)
    local_names = {tool.name for tool in local_mcp_tools(host.service, claim_tool)}
    cloud_names = {tool.name for tool in mcp_tools(host.service)}
    shared = {"get_inbox", "ack_inbox", "display_to_user", "send_message"}
    assert (shared | {"claim_identity"}).issubset(local_names)
    assert shared.issubset(cloud_names)
    assert "claim_identity" not in cloud_names


async def test_mcp_tools_enforce_the_row_caller_rule_before_dispatch(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    tools = {tool.name: tool for tool in mcp_tools(host.service)}
    seen: list[str] = []

    async def refuse(raw: str) -> str:
        seen.append(raw)
        raise ValueError("caller refused")

    context = McpToolContext(principal=None, require_caller=refuse)
    status = await tools["get_status"].call({"agent": 305}, context)
    assert status["status"] == "idling"
    assert seen == []
    with pytest.raises(ValueError, match="caller refused"):
        _ = await tools["send_message"].call(
            {"caller": str(ROOT), "to": 305, "content": "hi"}, context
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
                "target_agent": 305,
                "interval_seconds": 29,
            },
        ),
        (
            CreateScheduleQuery,
            {
                "name": "n",
                "trigger_kind": "at",
                "message": "m",
                "target_agent": 305,
                "run_at": "2026-12-18T09:00:00",
            },
        ),
        (
            CreateScheduleQuery,
            {"name": "n", "trigger_kind": "cron", "message": "m", "target_agent": 305},
        ),
        (ManageScheduleQuery, {"schedule_id": 1, "action": "pause"}),
        (MemorySearchQuery, {"query": "q", "k": 51}),
        (MemoryReadQuery, {"path": "/etc/passwd"}),
        (MemoryReadQuery, {"path": "notes/../secret.md"}),
        (MemoryReadQuery, {"path": r"notes\secret.md"}),
        (GetStatusQuery, {"agent": True}),
        (GetStatusQuery, {"agent": 2**63}),
        (SendMessageQuery, {"to": 305, "content": "hi"}),
        (SendMessageQuery, {"caller": "", "to": 305, "content": "hi"}),
        (SendMessageQuery, {"caller": ROOT, "to": 305, "content": "hi", "delivery": "later"}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "harness": "bogus"}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "prompt": "x" * 16_385}),
        (SpawnAgentQuery, {"caller": ROOT, "model": "m", "display_to_user": "false"}),
        (InterruptAgentQuery, {"agent": 305, "extra": True}),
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
    alias = CreateScheduleQuery.model_validate({**base, "target_agent": " 305 "})
    assert alias.target_agent == "305" and "caller" not in alias.model_fields_set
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
    status = GetStatusQuery.model_validate({"agent": " 305 "})
    assert status.agent == "305"
    last = GetLastMessageQuery.model_validate({"agent": "0190a000-0000-7000-8000-000000000001"})
    assert last.agent == "0190a000-0000-7000-8000-000000000001"
    assert ListMachinesQuery.model_validate({}).model_dump() == {}
    sent = SendMessageQuery.model_validate({"caller": "u-1", "to": " 305 ", "content": " hi "})
    assert (sent.caller, sent.to, sent.content, sent.delivery) == ("u-1", "305", " hi ", None)
    queued = SendMessageQuery.model_validate(
        {"caller": "u-1", "to": 305, "content": "hi", "delivery": "queue"}
    )
    assert queued.delivery is InboxDelivery.QUEUE
    with pytest.raises(ValidationError):
        _ = SendMessageQuery.model_validate(
            {"caller": "u-1", "to": 305, "content": "hi", "delivery": 1}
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
    interrupted = InterruptAgentQuery.model_validate({"agent": 305, "message": "  "})
    assert interrupted.message == "  "


def test_mcp_schedule_run_at_requires_an_aware_one_shot() -> None:
    base: dict[str, object] = {"name": "ping", "trigger_kind": "at", "message": "tick"}
    run_at = "2026-12-18T09:00:00+00:00"
    for bad_run_at in ("yesterday", "2026-12-18T09:00:00"):
        with pytest.raises(ValidationError):
            _ = CreateScheduleQuery.model_validate(
                {**base, "target_agent": 305, "run_at": bad_run_at}
            )
    for recurring in (
        {"trigger_kind": "cron", "cron_expr": "0 * * * *"},
        {"trigger_kind": "every", "interval_seconds": 60},
    ):
        with pytest.raises(ValidationError, match="only supported"):
            _ = CreateScheduleQuery.model_validate(
                {**base, **recurring, "target_agent": 305, "run_at": run_at}
            )


def test_public_mcp_stays_message_only_while_local_mcp_accepts_scripts(tmp_path: Path) -> None:
    assert "script" in CreateSchedule.model_fields
    assert "script" not in CreateScheduleQuery.model_fields
    assert CreateScheduleQuery.model_fields["message"].is_required()
    assert "script" in CreateLocalScheduleQuery.model_fields
    assert not CreateLocalScheduleQuery.model_fields["message"].is_required()

    with pytest.raises(ValidationError):
        _ = CreateLocalScheduleQuery.model_validate(
            {
                "name": "both",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "script": "x",
                "message": "m",
                "target_agent": 305,
            }
        )
    with pytest.raises(ValidationError):
        _ = CreateLocalScheduleQuery.model_validate(
            {
                "name": "neither",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "target_agent": 305,
            }
        )
    with pytest.raises(ValidationError):
        _ = CreateLocalScheduleQuery.model_validate(
            {"name": "no-target", "trigger_kind": "every", "interval_seconds": 60, "message": "m"}
        )
    parsed = CreateLocalScheduleQuery.model_validate(
        {"name": "local-script", "trigger_kind": "every", "interval_seconds": 60, "script": "pass"}
    )
    assert parsed.script == "pass" and parsed.target_agent is None

    host = capability_host(tmp_path)

    async def claim(_args: object, _context: McpToolContext) -> dict[str, object]:
        return {}

    claim_tool = McpTool("claim_identity", {"name": "claim_identity"}, claim)
    cloud = {tool.name: tool for tool in mcp_tools(host.service)}
    local = {tool.name: tool for tool in local_mcp_tools(host.service, claim_tool)}
    cloud_props = _OBJ.validate_python(cloud["create_schedule"].descriptor["inputSchema"])[
        "properties"
    ]
    local_props = _OBJ.validate_python(local["create_schedule"].descriptor["inputSchema"])[
        "properties"
    ]
    assert "script" not in _OBJ.validate_python(cloud_props)
    assert "script" in _OBJ.validate_python(local_props)


def test_schedule_sdk_and_mcp_request_contracts_have_field_parity() -> None:
    create_renames = {"target": "target_agent"}
    # With a script, which only the SDK takes, the message is optional there.
    sdk_create = set(CreateSchedule.model_fields) - {"action", "script"}
    mcp_create = set(CreateScheduleQuery.model_fields) - {"caller"}
    assert {create_renames.get(name, name) for name in sdk_create} == mcp_create
    assert CreateScheduleQuery.model_fields["target_agent"].is_required()
    assert not CreateSchedule.model_fields["target"].is_required()
    sdk_properties = _OBJ.validate_python(CreateSchedule.model_json_schema()["properties"])
    mcp_properties = _OBJ.validate_python(CreateScheduleQuery.model_json_schema()["properties"])
    for sdk_name in sdk_create - {"target", "run_at", "message"}:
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
            "target": 305,
            "run_at": datetime(2026, 12, 18, 9, 0, tzinfo=UTC),
        }
    )
    mcp_query = CreateScheduleQuery.model_validate({**base, "target_agent": 305, "run_at": run_at})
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
                "target": 305,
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
        (ReadAgentStatus, {"action": "agent_status", "target": True}),
        (ReadAgentLastMessage, {"action": "agent_last_message", "target": 0}),
    ],
)
def test_sdk_peer_read_requests_fail_fast_on_invalid_wire_arguments(
    model: type[ReadAgentStatus | ReadAgentLastMessage], args: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        _ = model.model_validate(args)


@pytest.mark.parametrize(
    ("model", "args"),
    [
        (SendToAgent, {"action": "send", "target": "305", "operation_key": "k", "content": "x"}),
        (SendToAgent, {"action": "send", "target": 305, "content": "x"}),
        (
            SendToAgent,
            {
                "action": "send",
                "target": 305,
                "operation_key": "k",
                "content": "x",
                "delivery": "later",
            },
        ),
        (SpawnAgent, {"action": "spawn", "model": "m"}),
        (SpawnAgent, {"action": "spawn", "model": "m", "label": "a\nb"}),
        (SpawnAgent, {"action": "spawn", "model": "m", "label": "worker", "extra": True}),
        (InterruptAgent, {"action": "agent_interrupt", "target": 305, "message": "   "}),
    ],
)
def test_sdk_peer_effect_requests_fail_fast_on_invalid_wire_arguments(
    model: type[SendToAgent | SpawnAgent | InterruptAgent], args: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        _ = model.model_validate(args)


@pytest.mark.parametrize(
    "args",
    [
        {"target": "305", "operation_key": "one", "content": "tick"},
        {"target": 305, "content": "tick"},
        {"target": 305, "operation_key": "one", "content": "tick", "extra": True},
    ],
)
def test_schedule_send_fails_fast_on_invalid_wire_arguments(args: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _ = SendFromSchedule.model_validate(args)
