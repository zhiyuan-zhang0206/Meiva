"""Process test for a standalone Bridge and a Host without provider records."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import BinaryIO

import httpx
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.timeline_v4 import TimelinePageV4
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_authority.authority_store import (
    AgentAuthorityStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_contracts import (
    BridgeClaimResult,
    BridgeClientCredentials,
    BridgeGrant,
)
from meiva_meta_harness.browser_http.contracts.routes import (
    BRIDGE_ADMIN_CLIENTS,
    BRIDGE_ADMIN_GRANTS,
    MCP_LOCAL,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    request_digest,
)
from meiva_meta_harness.domain.inbox.sqlite_store import insert_inbound
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    configure_node,
    get_when,
    lease_fixture_ports,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
)

_OBJ = TypeAdapter(dict[str, object])
_CASCADE = "fixture-cascade"
_AGENT = str(AGENT)
_TIMELINE = f"/api/agents/{AGENT}/timeline?order=desc"
type Reply = tuple[int, dict[str, object]]
type Handler = Callable[[str, dict[str, str], dict[str, object]], Awaitable[Reply]]


@asynccontextmanager
async def _serve(handler: Handler) -> AsyncGenerator[int]:
    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").splitlines()
            method, path, _ = head[0].split()
            fields = dict(line.lower().split(": ", 1) for line in head[1:] if line)
            if method == "POST":
                body = await reader.readexactly(int(fields["content-length"]))
                status, reply = await handler(path, fields, _OBJ.validate_json(body))
            else:
                status, reply = 503, {}
            wire = json.dumps(reply).encode()
            writer.write(
                f"HTTP/1.1 {status} Test\r\nContent-Length: {len(wire)}\r\nConnection: close\r\n\r\n".encode()
                + wire
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    listener = await asyncio.start_server(respond, "127.0.0.1", 0)
    async with listener:
        address = object_of(listener.sockets[0].getsockname)
        _, port = TypeAdapter(tuple[str, int]).validate_python(address)
        yield port


class _App:
    def __init__(self, record: Path, ticket: str) -> None:
        self.record = record
        self.ticket = ticket
        self.sent: list[str] = []

    async def rpc(self, path: str, headers: dict[str, str], body: dict[str, object]) -> Reply:
        assert headers.get("x-codeium-csrf-token") == self.ticket
        if path.endswith("/GetConversationMetadata"):
            assert body == {"conversationId": _CASCADE}
            return 200, {"trajectoryId": "fixture-trajectory"}
        if path.endswith("/GetAllCascadeTrajectories"):
            return 200, {
                "trajectorySummaries": {
                    _CASCADE: {
                        "status": "CASCADE_RUN_STATUS_IDLE",
                        "stepCount": len(self.sent),
                    }
                }
            }
        if path.endswith("/GetCascadeTrajectorySteps"):
            assert body["cascadeId"] == _CASCADE
            raw_offset = body.get("stepOffset")
            offset = (
                raw_offset
                if isinstance(raw_offset, int) and not isinstance(raw_offset, bool)
                else 0
            )
            return 200, {
                "steps": [{"userInput": {"clientMessageId": key}} for key in self.sent[offset:]]
            }
        assert path.endswith("/SendUserCascadeMessage")
        key = body["clientMessageId"]
        assert isinstance(key, str)
        self.sent.append(key)
        with self.record.open("a") as stream:
            rows: tuple[dict[str, object], ...] = (
                {"type": "USER_INPUT", "content": "Native opening", "clientMessageId": key},
                {"type": "PLANNER_RESPONSE", "content": "Bridge-pushed reply", "tool_calls": []},
            )
            for row in rows:
                _ = stream.write(json.dumps({**row, "status": "DONE"}) + "\n")
        return 200, {}


def _register_endpoint(home: Path, port: int, ticket: str) -> None:
    registry = home / ".gemini" / "antigravity" / "daemon" / "hub_fixture.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    _ = registry.write_text(json.dumps({"httpPort": port, "csrfToken": ticket}))


async def _start_bridge(
    home: Path,
    host_url: str,
    record: Path,
    binding: BridgeClaimResult,
    env: dict[str, str],
    output: BinaryIO,
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("meiva-external-bridge")),
        "--bridge-url",
        f"{host_url}/bridge/v1",
        "--token-file",
        str(home / "token"),
        "--pairing-file",
        str(home / "pairing"),
        "--agent-uuid",
        _AGENT,
        "--binding-id",
        binding.binding_id,
        "--generation",
        str(binding.generation),
        "--session-id",
        _CASCADE,
        "--transcript-path",
        str(record),
        "--state-dir",
        str(home / "sender"),
        env={**env, "MEIVA_CONFIG_FETCH": "skip"},
        cwd=home,
        stdout=output,
        stderr=asyncio.subprocess.STDOUT,
    )


def _stage_record(home: Path) -> Path:
    record = home / _CASCADE / ".system_generated" / "logs" / "transcript_full.jsonl"
    record.parent.mkdir(parents=True)
    record.touch()
    return record


def _stage_bound_host(home: Path, port: int) -> tuple[Path, Path, int]:
    home.mkdir()
    config = configure_node(home, port)
    document = read_node_document(home, config)
    (agent,) = TypeAdapter(list[dict[str, object]]).validate_python(document["agents"])
    agent["harness"] = Harness.ANTIGRAVITY.value
    document.update(agents=[agent], antigravity="/usr/bin/false")
    save_node_config(home, config, document)
    database = home / "state" / "agents" / _AGENT / "agent.db"
    database.parent.mkdir(parents=True)
    AGENT_DB.ensure(database, darwin=False, timeout_s=2)
    with AGENT_DB.write(database, darwin=False, timeout_s=2) as conn:
        AgentAuthorityStore(CLUSTER, AGENT, "mini").initialize(conn)
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
        request = InboundRequest(
            AGENT,
            OriginPrincipal(f"user:{CLUSTER}"),
            OperationKey("bridge-contract"),
            "chat",
            "Pending before Bridge start",
            delivery=InboxDelivery.STEER,
        )
        inbox_id = insert_inbound(conn, request, digest=request_digest(request)).inbox_id
    return config, database, inbox_id


async def _local_call(
    client: httpx.AsyncClient, model_token: str, name: str, arguments: dict[str, object]
) -> dict[str, object]:
    response = await client.post(
        MCP_LOCAL,
        headers={"Authorization": f"Bearer {model_token}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    _ = response.raise_for_status()
    result = _OBJ.validate_python(_OBJ.validate_json(response.content)["result"])
    assert result.get("isError") is not True, result
    return _OBJ.validate_python(result["structuredContent"])


async def _provision(
    client: httpx.AsyncClient, bridge_home: Path, host_home: Path
) -> tuple[BridgeClaimResult, str]:
    response = await client.post(BRIDGE_ADMIN_CLIENTS, json={"agent_uuid": _AGENT})
    _ = response.raise_for_status()
    creds = BridgeClientCredentials.model_validate_json(response.content)
    native = {"provider": "antigravity", "native_session_id": _CASCADE}
    response = await client.post(BRIDGE_ADMIN_GRANTS, json={"client_id": creds.client_id, **native})
    _ = response.raise_for_status()
    grant = BridgeGrant.model_validate_json(response.content)
    claim = await _local_call(
        client,
        creds.model_token,
        "claim_identity",
        {
            "agent_uuid": _AGENT,
            **native,
            "claim_grant": grant.claim_grant,
            "operation_key": "process-test-claim",
            "label": "Process Bridge",
        },
    )
    binding = BridgeClaimResult.model_validate_json(json.dumps(claim))
    assert binding.state == "pending_bridge"
    assert binding.workspace == str((host_home / "workspace").resolve())
    _ = (bridge_home / "token").write_text(creds.daemon_token)
    _ = (bridge_home / "pairing").write_text(grant.pairing)
    return binding, creds.model_token


def _has_delivered_projection(response: httpx.Response, inbox_id: int) -> bool:
    if response.status_code != 200:
        return False
    timeline = TimelinePageV4.model_validate_json(response.content)
    rows = list(timeline.items)
    return (
        timeline.run_status == "idle"
        and any(row.inbox_id == inbox_id and row.status.value == "completed" for row in rows)
        and any(row.payload == "Bridge-pushed reply" for row in rows)
    )


async def test_standalone_bridge_delivers_and_projects_without_host_provider_io(
    tmp_path: Path,
) -> None:
    bridge_home, host_home = tmp_path / "bridge", tmp_path / "host"
    record = _stage_record(bridge_home)
    provider = _App(record, "fixture-ticket")
    host_port, gateway_port = lease_fixture_ports(2)
    config, database, inbox_id = _stage_bound_host(host_home, host_port)
    url = f"http://127.0.0.1:{gateway_port}"

    async def start(env: dict[str, str], output: BinaryIO) -> asyncio.subprocess.Process:
        return await start_host(
            host_home,
            config,
            {**env, "MEIVA_CONFIG_FETCH": "skip"},
            output,
            browser_port=gateway_port,
        )

    async with (
        serve_fixture(host_home, "host-start.log", start),
        _serve(provider.rpc) as port,
        httpx.AsyncClient(base_url=url, headers={"Authorization": f"Bearer {HOST_TOKEN}"}) as host,
    ):
        _ = await get_when(host, "/healthz", lambda response: response.status_code == 200)
        binding, model_token = await _provision(host, bridge_home, host_home)
        _register_endpoint(bridge_home, port, provider.ticket)
        start_bridge = partial(_start_bridge, bridge_home, url, record, binding)
        async with serve_fixture(bridge_home, "bridge.log", start_bridge):
            _ = await get_when(
                host, _TIMELINE, lambda resp: _has_delivered_projection(resp, inbox_id)
            )
            published = await _local_call(
                host,
                model_token,
                "display_to_user",
                {
                    "caller": _AGENT,
                    "content": "Explicit local publication",
                    "operation_key": "local-display",
                },
            )
            assert published["content"] == "Explicit local publication"
        record.unlink()
        assert _has_delivered_projection(await host.get(_TIMELINE), inbox_id)
    (key,) = provider.sent
    with AGENT_DB.write(database, darwin=False, timeout_s=2) as conn:
        assert object_of(
            conn.execute(
                "SELECT a.binding_id, a.generation, r.native_key "
                "FROM host_client_inbox_ack AS a JOIN host_client_admission AS r USING(inbox_id) "
                "WHERE inbox_id = ?",
                (inbox_id,),
            ).fetchone
        ) == (binding.binding_id, binding.generation, key)
        assert (
            conn.execute(
                "SELECT 1 FROM host_bridge_event WHERE binding_id = ? "
                "AND json_extract(arp_event, '$.event.type') = 'input_in_context'",
                (binding.binding_id,),
            ).fetchone()
            is not None
        )
