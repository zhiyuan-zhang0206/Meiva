from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

import httpx
import jsonschema
import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.host.peer_capability import InterruptAgentResult, SpawnAgentQuery
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_host,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.service import (
    ExternalCaller,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    FixtureSession,
    FixtureSessionDriver,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    PeerNodeFixture,
    capability_bridge,
    two_node_birth_cluster,
)
from meiva_meta_harness.deploy_tools.composition.tests.managed.test_external_mcp_bridge import (
    mcp_client,
    setup_bridge_app,
    tool_call,
)
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAgentAliases
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT

_OBJ = TypeAdapter(dict[str, object])
_ROWS = TypeAdapter(list[dict[str, object]])


async def _init_session(client: httpx.AsyncClient) -> None:
    resp = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert resp.status_code == 200, resp.text
    client.headers.update({"Mcp-Session-Id": resp.headers["mcp-session-id"]})


async def _tool_catalog(client: httpx.AsyncClient) -> dict[str, dict[str, object]]:
    resp = await client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    )
    assert resp.status_code == 200, resp.text
    answer = _OBJ.validate_python(resp.json())
    result = _OBJ.validate_python(answer["result"])
    return {str(tool["name"]): tool for tool in _ROWS.validate_python(result["tools"])}


async def test_bridge_peer_send_and_interrupt_validate_strict_outputs(tmp_path: Path) -> None:
    app, bridge, _reg = setup_bridge_app(tmp_path)
    async with mcp_client(app) as client:
        await _init_session(client)
        tools = await _tool_catalog(client)
        sent = await tool_call(
            client,
            "send_message",
            {
                "caller": str(AGENT),
                "to": "405",
                "content": "peer hello",
                "operation_key": "peer-send-1",
            },
        )
        idle_interrupt = await tool_call(client, "interrupt_agent", {"agent": "405"})
        interrupted = await tool_call(
            client,
            "interrupt_agent",
            {"agent": 405, "message": "stop", "operation_key": "peer-int-1"},
        )
        assert sent == {
            "uuid": str(AGENT),
            "alias": 405,
            "label": None,
            "delivered": True,
            "inbox_id": sent["inbox_id"],
        }
        assert isinstance(sent["inbox_id"], int)
        assert idle_interrupt == {
            "uuid": str(AGENT),
            "alias": 405,
            "label": None,
            "interrupted": False,
            "inbox_id": None,
        }
        assert interrupted["uuid"] == str(AGENT)
        assert interrupted["interrupted"] is False
        assert interrupted["inbox_id"] is None
        with bridge.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            facts = read_inbound_facts(conn, AGENT, after_id=0, limit=20)
        assert [fact.content for fact in facts if fact.content == "stop"] == ["stop"]
        for name, payload in (
            ("send_message", sent),
            ("interrupt_agent", idle_interrupt),
            ("interrupt_agent", interrupted),
        ):
            output_schema = _OBJ.validate_python(tools[name]["outputSchema"])
            jsonschema.validate(payload, output_schema)


@pytest.mark.parametrize(
    ("delivery", "stored"),
    [
        (None, InboxDelivery.STEER),
        ("steer", InboxDelivery.STEER),
        ("queue", InboxDelivery.QUEUE),
    ],
)
async def test_bridge_peer_send_stores_the_chosen_delivery(
    tmp_path: Path, delivery: str | None, stored: InboxDelivery
) -> None:
    app, bridge, _reg = setup_bridge_app(tmp_path)
    async with mcp_client(app) as client:
        await _init_session(client)
        arguments: dict[str, object] = {
            "caller": str(AGENT),
            "to": "405",
            "content": "delivery ping",
            "operation_key": f"delivery-send-{delivery}",
        }
        if delivery is not None:
            arguments["delivery"] = delivery
        sent = await tool_call(client, "send_message", arguments)
        assert sent["delivered"] is True
    with bridge.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        facts = read_inbound_facts(conn, AGENT, after_id=0, limit=20)
    assert [(fact.content, fact.delivery) for fact in facts if fact.content == "delivery ping"] == [
        ("delivery ping", stored)
    ]


async def test_bridge_peer_effects_admit_only_matching_known_callers(tmp_path: Path) -> None:
    app, bridge, registered = setup_bridge_app(tmp_path)
    unknown = "01900000-0000-7000-8000-000000009999"
    async with mcp_client(app) as client:
        await _init_session(client)
        with bridge.open_db(read_only=True) as conn:
            before = tuple(conn.iterdump())
        for name, arguments in (
            (
                "send_message",
                {"to": 405, "content": "must not deliver", "operation_key": "bad-send"},
            ),
            ("spawn_agent", {"model": "must-not-spawn", "label": "worker"}),
        ):
            disagreed = await tool_call(
                client,
                name,
                {**arguments, "caller": str(AGENT)},
                headers={"X-Meiva-Agent-UUID": str(OTHER_AGENT)},
                expect_error=True,
            )
            assert "disagrees" in str(disagreed["content"])
            unknown_caller = await tool_call(
                client,
                name,
                {**arguments, "caller": unknown},
                expect_error=True,
            )
            assert "Unknown caller" in str(unknown_caller["content"])
        with bridge.open_db(read_only=True) as conn:
            assert tuple(conn.iterdump()) == before
        with bridge.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_inbound_facts(conn, AGENT, after_id=0, limit=20) == []
        assert registered == []


async def test_bridge_peer_spawn_local_validates_strict_outputs(
    tmp_path: Path,
) -> None:
    app, _bridge, _reg = setup_bridge_app(tmp_path)
    async with mcp_client(app) as client:
        await _init_session(client)
        tools = await _tool_catalog(client)
        spawned = await tool_call(
            client,
            "spawn_agent",
            {
                "caller": str(AGENT),
                "model": "child-model",
                "harness": "codex",
                "prompt": "do work",
                "label": "child",
            },
        )
        assert spawned["model"] == "child-model"
        assert spawned["harness"] == "codex"
        assert spawned["machine"] == "mini"
        assert isinstance(spawned["uuid"], str)
        spawned_alias = spawned["alias"]
        assert isinstance(spawned_alias, int)
        output_schema = _OBJ.validate_python(tools["spawn_agent"]["outputSchema"])
        jsonschema.validate(spawned, output_schema)


def _peer_bridge(
    node: PeerNodeFixture,
    *,
    provider_roster: Mapping[UUID, Harness],
    aliases: LegacyAgentAliases | None,
) -> HostExternalMcpBridge:
    return capability_bridge(
        state_dir=node.home / "state",
        local_node=node.name,
        writes=node.writes,
        provider_roster=provider_roster,
        aliases=aliases,
        turns=node.turns,
        clock=lambda: node.now_box[0],
        allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000999"),
        birth_service=node.birth,
        agent_calls=node.calls,
        peer_directory=node.directory,
    )


async def test_bridge_peer_effects_reach_a_remote_host_through_peer_calls(
    tmp_path: Path,
) -> None:
    async with two_node_birth_cluster(tmp_path) as (mini, air):
        air.known.add(OriginPrincipal("external:mcp"))
        aliases = LegacyAgentAliases({405: AGENT}, {AGENT: 405})
        mini_bridge = _peer_bridge(
            mini,
            provider_roster={AGENT: Harness.CLAUDE_CODE},
            aliases=aliases,
        )
        _ = _peer_bridge(air, provider_roster={}, aliases=None)
        query = SpawnAgentQuery(
            caller=str(AGENT),
            model="child-model",
            label="Remote Worker",
            machine="air",
            prompt="remote work",
        )
        spawned = await mini_bridge.capabilities.spawn_agent(query, ExternalCaller(str(AGENT)))
        assert spawned.machine == "air"
        assert spawned.harness is None
        assert spawned.alias > 1000
        child = air.birth.lookup(spawned.alias)
        assert child is not None and child in air.active
        assert spawned.uuid == str(child)
        record_host(
            mini.writes.node.host_db,
            child,
            "air",
            local_node=mini.writes.node.local_node,
        )

        interrupted = await mini_bridge.capabilities.interrupt_agent(
            spawned.alias,
            ExternalCaller(None),
            message="stop remote",
            operation_key="bridge-remote-interrupt",
        )
        assert interrupted == InterruptAgentResult(
            uuid=str(child),
            alias=spawned.alias,
            label=None,
            interrupted=False,
            inbox_id=None,
        )
        default_interrupt = await mini_bridge.capabilities.interrupt_agent(
            spawned.alias,
            ExternalCaller(None),
            message=None,
            operation_key=None,
        )
        assert default_interrupt == InterruptAgentResult(
            uuid=str(child),
            alias=spawned.alias,
            label=None,
            interrupted=False,
            inbox_id=None,
        )
        with air.writes.local_turn_transaction(child, write=False) as (conn, _):
            facts = read_inbound_facts(conn, child, after_id=0, limit=10)
        assert [(fact.content, fact.receipt.principal.value) for fact in facts] == [
            ("remote work", "external:mcp"),
            ("stop remote", "external:mcp"),
        ]


async def test_bridge_status_and_interrupt_read_the_delivery_loop(tmp_path: Path) -> None:
    async with two_node_birth_cluster(tmp_path) as (mini, _air):
        session = FixtureSession()
        selection = iter(("first", "next", "stop-note"))
        delivery = DeliveryService(
            mini.writes,
            system_clock(),
            FixtureSessionDriver(session),
            mint_selection=lambda: next(selection),
        )
        bridge = capability_bridge(
            state_dir=mini.home / "state",
            local_node=mini.name,
            writes=mini.writes,
            provider_roster={AGENT: Harness.CLAUDE_CODE},
            aliases=LegacyAgentAliases({405: AGENT}, {AGENT: 405}),
            turns=delivery,
            clock=lambda: mini.now_box[0],
            allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000998"),
            birth_service=mini.birth,
            agent_calls=mini.calls,
        )
        wake, stop = asyncio.Event(), asyncio.Event()
        worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
        try:
            delivery.queue_compact(AGENT, "test-open-session")
            assert await asyncio.wait_for(session.started.get(), 3) == "background-first"
            row = await bridge.capabilities.read_peer_status(405, ExternalCaller(None))
            assert row.status == "running"
            result = await bridge.capabilities.interrupt_agent(
                405, ExternalCaller(None), message=None, operation_key=None
            )
            assert result == InterruptAgentResult(
                uuid=str(AGENT),
                alias=405,
                label=None,
                interrupted=True,
                inbox_id=None,
            )
            assert await asyncio.wait_for(session.started.get(), 3) == "background-next"
            assert session.interrupted == ["background-first"]
        finally:
            stop.set()
            wake.set()
            await asyncio.wait_for(worker, 3)
