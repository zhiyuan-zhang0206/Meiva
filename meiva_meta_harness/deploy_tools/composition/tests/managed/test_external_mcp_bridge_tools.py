from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx
import jsonschema
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.agent_roster import (
    RosterAgent,
    directory_position,
    encode_directory_cursor,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedDirectory,
    RecordedSink,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import append_inline_publication

from .test_external_mcp_bridge import (
    call_rows,
    init_session,
    mcp_client,
    mcp_rpc,
    setup_bridge_app,
    tool_call,
)

_OBJ = TypeAdapter(dict[str, object])
_ROWS = TypeAdapter(list[dict[str, object]])

_NULL_A = UUID("01900000-0000-7000-8000-000000000490")
_NULL_B = UUID("01900000-0000-7000-8000-000000000491")
_TOP = "0190b000-0000-7000-8000-000000000500"
_TIE = "0190b000-0000-7000-8000-000000000305"
_TOP_ACTIVE = datetime(2027, 1, 2, tzinfo=UTC)
_TIE_ACTIVE = datetime(2027, 1, 1, tzinfo=UTC)


def _cursor(agent: str | UUID, active: datetime | None = None) -> str:
    return encode_directory_cursor(directory_position(UUID(str(agent)), active))


def _seed_directory(bridge: HostExternalMcpBridge) -> tuple[str, ...]:
    directory = bridge.peer_directory
    assert isinstance(directory, RecordedDirectory)
    directory.rows = (
        RosterAgent(
            agent=UUID(_TOP),
            alias=500,
            node="air",
            label="Hidden Lead",
            harness="codex",
            display_to_user=False,
            last_active_at=_TOP_ACTIVE,
        ),
        RosterAgent(
            agent=UUID(_TIE),
            alias=305,
            node="air",
            label="",
            harness="codex",
            display_to_user=True,
            last_active_at=_TIE_ACTIVE,
        ),
    )
    with bridge.open_db(read_only=True) as conn:
        return tuple(conn.iterdump())


async def _directory_round_trip(client: httpx.AsyncClient) -> dict[str, object]:
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_agents"}}
    denied = await client.post("/mcp", json=rpc, headers={"Authorization": "Bearer invalid"})
    assert denied.status_code == 401
    catalog = await mcp_rpc(client, "tools/list", {})
    tools = [
        tool for tool in _ROWS.validate_python(catalog["tools"]) if tool["name"] == "list_agents"
    ]
    assert len(tools) == 1
    tool = tools[0]
    omitted = await mcp_rpc(client, "tools/call", {"name": "list_agents"})
    assert omitted["isError"] is False
    page = _OBJ.validate_python(omitted["structuredContent"])
    output = _OBJ.validate_python(tool["outputSchema"])
    assert "$defs" in output
    jsonschema.validate(page, output)
    assert json.loads(str(_ROWS.validate_python(omitted["content"])[0]["text"])) == page
    nullable = {"query": None, "limit": None, "cursor": None, "display_to_user": None}
    jsonschema.validate(nullable, _OBJ.validate_python(tool["inputSchema"]))
    assert await tool_call(client, "list_agents", nullable) == page
    return page


async def test_authenticated_directory_schemas_filters_and_cursor(tmp_path: Path) -> None:
    app, bridge, _ = setup_bridge_app(
        tmp_path, extra_roster={_NULL_A: Harness.CODEX, _NULL_B: Harness.CLAUDE_CODE}
    )
    before = _seed_directory(bridge)
    async with mcp_client(app) as client:
        page = await _directory_round_trip(client)
        peer = {"uuid": str(AGENT), "alias": 305, "label": None}
        top = {"uuid": _TOP, "alias": 500, "label": "Hidden Lead"}
        tie = {"uuid": _TIE, "alias": 305, "label": ""}
        tail = [{"uuid": str(agent), "alias": None, "label": None} for agent in (_NULL_B, _NULL_A)]
        assert page == {
            "agents": [top, tie, peer, *tail],
            "total": 5,
            "next_cursor": None,
            "unavailable_hosts": [],
        }
        after_top, after_tie = _cursor(_TOP, _TOP_ACTIVE), _cursor(_TIE, _TIE_ACTIVE)
        for args, expected, total, cursor in (
            ({"limit": 1}, [top], 5, after_top),
            ({"cursor": after_top, "limit": 1}, [tie], 4, after_tie),
            ({"limit": 2}, [top, tie], 5, after_tie),
            ({"cursor": after_tie}, [peer, *tail], 3, None),
            ({"cursor": _cursor(_NULL_A)}, [], 0, None),
            ({"limit": 4}, [top, tie, peer, tail[0]], 5, _cursor(_NULL_B)),
            ({"display_to_user": True}, [tie, peer, *tail], 4, None),
            ({"display_to_user": False, "query": "  LEAD  "}, [top], 1, None),
            ({"query": f" {_TOP} "}, [top], 1, None),
            ({"query": "305"}, [tie, peer], 2, None),
        ):
            assert await tool_call(client, "list_agents", args) == {
                "agents": expected,
                "total": total,
                "next_cursor": cursor,
                "unavailable_hosts": [],
            }
    with bridge.open_db(read_only=True) as conn:
        assert tuple(conn.iterdump()) == before


async def test_authenticated_directory_rejects_invalid_arguments(tmp_path: Path) -> None:
    app, _bridge, _ = setup_bridge_app(tmp_path)
    async with mcp_client(app) as client:
        invalid: tuple[object, ...] = (
            None,
            [],
            "",
            1,
            False,
            {"query": 4},
            {"query": "q" * 201},
            {"display_to_user": "false"},
            {"cursor": 500},
            {"cursor": "500"},
            {"before_alias": 500},
            {"limit": True},
            {"limit": 0},
            {"limit": 201},
            {"caller": str(AGENT)},
        )
        for args in invalid:
            result = await mcp_rpc(client, "tools/call", {"name": "list_agents", "arguments": args})
            assert set(result) == {"content", "isError"} and result["isError"] is True
            assert _ROWS.validate_python(result["content"])[0]["type"] == "text"


async def test_bridge_schedules_reach_a_local_agent_through_the_engine(tmp_path: Path) -> None:
    app, bridge, _reg = setup_bridge_app(tmp_path)

    async with mcp_client(app) as client:
        await init_session(client)
        _ = await tool_call(client, "get_schedule", {"schedule_id": 4242}, expect_error=True)
        _ = await tool_call(
            client,
            "manage_schedule",
            {"schedule_id": 4242, "action": "disable"},
            expect_error=True,
        )
        bad = {"name": "bad", "trigger_kind": "every", "interval_seconds": 60}
        # A script runs any code as the user, so no MCP client may leave one here.
        for script in ({"message": "Tick", "target_agent": 305}, {"target_agent": 305}, {}):
            refused = bad | script | {"script": "print(1)"}
            _ = await tool_call(client, "create_schedule", refused, expect_error=True)
        assert await call_rows(client, "list_schedules", {}, "schedules") == []
        mismatched = await tool_call(
            client,
            "create_schedule",
            {
                "name": "Ping",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "message": "Tick",
                "target_agent": "305",
                "caller": str(AGENT),
            },
            headers={"X-Meiva-Agent-UUID": str(OTHER_AGENT)},
            expect_error=True,
        )
        assert "disagrees" in str(mismatched["content"])
        sched = await tool_call(
            client,
            "create_schedule",
            {
                "name": "Ping",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "message": "Tick",
                "target_agent": "305",
            },
        )
        sid = sched["id"]
        assert isinstance(sid, int)
        assert sched["source"] == "machine"
        assert str(sched["creator_agent_uuid"] or "") == ""
        assert (await tool_call(client, "get_schedule", {"schedule_id": sid}))["name"] == "Ping"
        assert len(await call_rows(client, "list_schedules", {}, "schedules")) == 1
        run_now = await tool_call(
            client, "manage_schedule", {"schedule_id": sid, "action": "run_now"}
        )
        assert run_now["action"] == "run_now"
        sink = bridge.schedule_engine.sink
        assert isinstance(sink, RecordedSink)
        assert [(sent[0], sent[1], sent[3]) for sent in sink.sent] == [("node", AGENT, "Tick")]
        cancelled = await tool_call(
            client, "manage_schedule", {"schedule_id": sid, "action": "cancel"}
        )
        assert cancelled["status"] == "cancelled"
        _ = await tool_call(client, "get_schedule", {"schedule_id": sid}, expect_error=True)


async def test_bridge_memory_and_retired_subscription_tools(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memory"
    (mem_dir / "notes").mkdir(parents=True)
    _ = (mem_dir / "notes" / "alpha.md").write_text(
        "# Alpha\nCluster parity note line\n", encoding="utf-8"
    )
    app, _bridge, _reg = setup_bridge_app(tmp_path, memory_root=mem_dir)

    async with mcp_client(app) as client:
        await init_session(client)
        # Without a configured memory-search service, search skips cleanly (no keyword fallback).
        skipped_hits = await call_rows(client, "memory_search", {"query": "parity"}, "results")
        assert skipped_hits == []
        read_res = await tool_call(client, "memory_read", {"path": "notes/alpha.md"})
        assert "Cluster parity" in str(read_res["content"])
        _ = await tool_call(client, "memory_read", {"path": "../secret.txt"}, expect_error=True)
        for removed in ("subscribe_events", "unsubscribe_events", "list_subscriptions"):
            _ = await tool_call(client, removed, {}, expect_error=True)


async def _assert_invalid_operation_arguments(client: httpx.AsyncClient, schedule_id: int) -> None:
    invalid: tuple[tuple[str, object], ...] = (
        ("list_schedules", {"extra": True}),
        ("get_schedule", {"schedule_id": 0}),
        ("get_schedule", {"schedule_id": "1"}),
        ("get_schedule", {"schedule_id": schedule_id, "extra": True}),
        ("create_schedule", {"name": "n", "trigger_kind": "every", "message": "m"}),
        (
            "create_schedule",
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": 305,
                "interval_seconds": 60,
                "extra": True,
            },
        ),
        (
            "create_schedule",
            {
                "name": "n",
                "trigger_kind": "at",
                "message": "m",
                "target_agent": 305,
                "run_at": "2026-12-18T09:00:00",
            },
        ),
        (
            "create_schedule",
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": True,
                "interval_seconds": 60,
            },
        ),
        (
            "create_schedule",
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": 305,
                "interval_seconds": 60,
                "caller": None,
            },
        ),
        (
            "create_schedule",
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": 305,
                "interval_seconds": 60,
                "caller": "01900000-0000-7000-8000-000000009999",
            },
        ),
        ("manage_schedule", {"schedule_id": schedule_id, "action": "pause"}),
        ("manage_schedule", {"schedule_id": 0, "action": "disable"}),
        ("memory_search", {"query": "   "}),
        ("memory_search", {"query": "q", "k": 0}),
        ("memory_search", {"query": "q", "k": 51}),
        ("memory_search", {"query": "q", "extra": True}),
        ("memory_read", {"path": "../secret.md"}),
        ("memory_read", {"path": "/etc/passwd"}),
        ("memory_read", {"path": r"alpha.md\r"}),
        ("memory_read", {"path": "alpha.md", "extra": True}),
        ("get_status", {}),
        ("get_status", {"agent": "   "}),
        ("get_status", {"agent": True}),
        ("get_status", {"agent": 305, "extra": True}),
        ("get_status", {"agent": 305, "caller": str(AGENT)}),
        ("get_last_message", {}),
        ("get_last_message", {"agent": 0}),
        ("list_machines", {"extra": True}),
        ("send_message", {}),
        ("send_message", {"caller": str(AGENT), "to": 305}),
        ("send_message", {"caller": str(AGENT), "to": 305, "content": "hi", "extra": True}),
        ("send_message", {"caller": "", "to": 305, "content": "hi"}),
        ("spawn_agent", {"caller": str(AGENT)}),
        ("spawn_agent", {"caller": str(AGENT), "model": "m"}),
        ("spawn_agent", {"caller": str(AGENT), "model": "m", "label": None}),
        ("spawn_agent", {"caller": str(AGENT), "model": "m", "label": ""}),
        ("spawn_agent", {"caller": str(AGENT), "model": "m", "label": "   "}),
        ("spawn_agent", {"caller": str(AGENT), "model": "   ", "label": "worker"}),
        (
            "spawn_agent",
            {"caller": str(AGENT), "model": "m", "label": "worker", "harness": "bogus"},
        ),
        ("spawn_agent", {"caller": str(AGENT), "model": "m", "label": "worker", "extra": True}),
        ("interrupt_agent", {}),
        ("interrupt_agent", {"agent": 305, "extra": True}),
        ("interrupt_agent", {"agent": 305, "message": 1}),
    )
    for name, arguments in invalid:
        result = await mcp_rpc(
            client,
            "tools/call",
            {"name": name, "arguments": arguments},
        )
        assert result.get("isError") is True, (name, arguments, result)
    empty = {"caller": str(AGENT), "to": 305, "content": "   "}
    refused = await tool_call(client, "send_message", empty, expect_error=True)
    assert "needs text or an attached file" in str(refused["content"])


def _checked_operation_tools(
    catalog: dict[str, object], operation_tools: tuple[str, ...]
) -> dict[str, dict[str, object]]:
    tools = {str(tool["name"]): tool for tool in _ROWS.validate_python(catalog["tools"])}
    for name in operation_tools:
        assert name in tools
        schema = _OBJ.validate_python(tools[name]["inputSchema"])
        assert schema["additionalProperties"] is False
        assert "outputSchema" in tools[name]
    for name in operation_tools:
        descriptors = [
            tool for tool in _ROWS.validate_python(catalog["tools"]) if tool["name"] == name
        ]
        assert len(descriptors) == 1
    return tools


async def test_operation_tools_advertise_strict_schemas_and_validate_outputs(
    tmp_path: Path,
) -> None:
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    _ = (mem_dir / "alpha.md").write_text("# Alpha\nCluster parity note\n", encoding="utf-8")
    app, _bridge, _reg = setup_bridge_app(tmp_path, memory_root=mem_dir)

    async with mcp_client(app) as client:
        await init_session(client)
        catalog = await mcp_rpc(client, "tools/list", {})
        operation_tools = (
            "get_status",
            "get_last_message",
            "list_machines",
            "send_message",
            "spawn_agent",
            "interrupt_agent",
            "list_schedules",
            "get_schedule",
            "create_schedule",
            "manage_schedule",
            "memory_search",
            "memory_read",
        )
        tools = _checked_operation_tools(catalog, operation_tools)

        created = await tool_call(
            client,
            "create_schedule",
            {
                "name": "Ping",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "message": "Tick",
                "target_agent": "305",
                "caller": str(AGENT),
            },
        )
        schedule_id = created["id"]
        assert isinstance(schedule_id, int)
        listed = await tool_call(client, "list_schedules", {})
        fetched = await tool_call(client, "get_schedule", {"schedule_id": schedule_id})
        managed = await tool_call(
            client, "manage_schedule", {"schedule_id": schedule_id, "action": "disable"}
        )
        hits = await tool_call(client, "memory_search", {"query": "parity"})
        note = await tool_call(client, "memory_read", {"path": "alpha.md"})
        with _bridge.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = append_inline_publication(
                conn,
                "fixture-inline",
                "inline last message",
                created_at=_bridge.clock(),
            )
        status = await tool_call(client, "get_status", {"agent": "305"})
        last = await tool_call(client, "get_last_message", {"agent": 305})
        machines = await tool_call(client, "list_machines", {})
        assert status["uuid"] == str(AGENT) and status["status"] == "idling"
        assert last["text"] == "inline last message"
        machine_rows = _ROWS.validate_python(machines["machines"])
        assert [row["name"] for row in machine_rows] == ["air", "mini"]
        for name, payload in (
            ("create_schedule", created),
            ("list_schedules", listed),
            ("get_schedule", fetched),
            ("manage_schedule", managed),
            ("memory_search", hits),
            ("memory_read", note),
            ("get_status", status),
            ("get_last_message", last),
            ("list_machines", machines),
        ):
            output_schema = _OBJ.validate_python(tools[name]["outputSchema"])
            jsonschema.validate(payload, output_schema)

        await _assert_invalid_operation_arguments(client, schedule_id)
