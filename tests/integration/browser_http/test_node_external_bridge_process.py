"""One Cascade joins a running Host through the local MCP and is served by the machine's Bridge."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import partial
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.live_chat import AgentRoster
from base.api_contracts.conversation.timeline_v4 import TimelinePageV4
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.transcript import app_record_root, record_paths
from meiva_meta_harness.agent_host.invocation.host_runtime.config import read_local_token
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_contracts import (
    BridgeClaimResult,
)
from meiva_meta_harness.browser_http.contracts.routes import MCP_LOCAL
from meiva_meta_harness.domain.peer_contract.trust import AgentNumbering
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file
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
    user_key,
)

_OBJ = TypeAdapter(dict[str, object])
_CASCADE = "00000000-0000-4000-a000-00000000f027"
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
    home: Path, host_home: Path, host_url: str, env: dict[str, str], output: BinaryIO
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("meiva-external-bridge")),
        "--bridge-url",
        f"{host_url}/bridge/v1",
        "--token-file",
        str(local_mcp_token_file(host_home)),
        "--state-dir",
        str(home / "sender"),
        env={**env, "MEIVA_CONFIG_FETCH": "skip"},
        cwd=home,
        stdout=output,
        stderr=asyncio.subprocess.STDOUT,
    )


def _stage_record(home: Path) -> Path:
    record, _ = record_paths(app_record_root(home), _CASCADE)
    record.parent.mkdir(parents=True)
    record.touch()
    return record


def _stage_host(home: Path, port: int, peer_port: int) -> Path:
    """A Host that can create Agents and has none of the session's identity configured."""
    home.mkdir()
    config = configure_node(home, port, sdk_peer_port=peer_port)
    document = read_node_document(home, config)
    workspaces = home.with_name("workspaces")
    workspaces.mkdir(mode=0o700)
    document.update(
        antigravity="/usr/bin/false",
        workspace_root=str(workspaces),
        agent_numbering=AgentNumbering("a" * 64, 100, (("mini", 0),)).wire_fields(),
    )
    save_node_config(home, config, document)
    return config


async def _local_call(
    client: httpx.AsyncClient, token: str, name: str, arguments: dict[str, object]
) -> dict[str, object]:
    response = await client.post(
        MCP_LOCAL,
        headers={"Authorization": f"Bearer {token}"},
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


async def _claim(client: httpx.AsyncClient, token: str) -> BridgeClaimResult:
    claim = await _local_call(
        client,
        token,
        "claim_identity",
        {"provider": "antigravity", "native_session_id": _CASCADE, "label": "Process Bridge"},
    )
    return BridgeClaimResult.model_validate_json(json.dumps(claim))


async def _send(client: httpx.AsyncClient, agent: UUID, content: str) -> None:
    response = await client.post(
        f"/api/agents/{agent}/inbox",
        json={
            "operation_key": user_key(content),
            "content": content,
            "delivery": InboxDelivery.STEER.value,
        },
    )
    assert response.is_success, response.text


def _shows_exchange(response: httpx.Response, message: str, replies: int) -> bool:
    """The message completed, and every reply of the Cascade reached the timeline."""
    if response.status_code != 200:
        return False
    timeline = TimelinePageV4.model_validate_json(response.content)
    return (
        timeline.run_status == "idle"
        and any(
            message in row.payload and row.inbox_id is not None and row.status.value == "completed"
            for row in timeline.items
        )
        and sum(row.payload == "Bridge-pushed reply" for row in timeline.items) == replies
    )


async def _listed_number(client: httpx.AsyncClient, agent: UUID) -> str | None:
    response = await client.get("/api/chat/live/agents")
    _ = response.raise_for_status()
    roster = AgentRoster.model_validate_json(response.content)
    return next(row.alias for row in roster.agents if row.agent == agent)


def _admissions(home: Path, claimed: BridgeClaimResult) -> list[str]:
    database = home / "state" / "agents" / str(claimed.agent_uuid) / "agent.db"
    with AGENT_DB.write(database, darwin=False, timeout_s=2) as conn:
        rows = object_of(
            conn.execute(
                "SELECT r.native_key FROM host_client_inbox_ack AS a "
                "JOIN host_client_admission AS r USING(inbox_id) "
                "WHERE a.binding_id = ? AND a.generation = ? ORDER BY inbox_id",
                (claimed.binding_id, claimed.generation),
            ).fetchall
        )
    return [key for (key,) in TypeAdapter(list[tuple[str]]).validate_python(rows)]


async def test_a_session_joins_and_is_served_by_the_machine_bridge(tmp_path: Path) -> None:
    bridge_home, host_home = tmp_path / "bridge", tmp_path / "host"
    provider = _App(_stage_record(bridge_home), "fixture-ticket")
    host_port, gateway_port, peer_port = lease_fixture_ports(3)
    config = _stage_host(host_home, host_port, peer_port)
    url = f"http://127.0.0.1:{gateway_port}"

    async def start(env: dict[str, str], output: BinaryIO) -> asyncio.subprocess.Process:
        return await start_host(
            host_home,
            config,
            {**env, "MEIVA_CONFIG_FETCH": "skip"},
            output,
            browser_port=gateway_port,
        )

    def serve_host() -> AbstractAsyncContextManager[asyncio.subprocess.Process]:
        return serve_fixture(host_home, "host-start.log", start)

    # The Bridge starts before the Host has minted its token and before any session has claimed.
    start_bridge = partial(_start_bridge, bridge_home, host_home, url)
    async with (
        _serve(provider.rpc) as port,
        httpx.AsyncClient(base_url=url, headers={"Authorization": f"Bearer {HOST_TOKEN}"}) as host,
        serve_fixture(bridge_home, "bridge.log", start_bridge) as bridge,
    ):
        _register_endpoint(bridge_home, port, provider.ticket)
        async with serve_host():
            _ = await get_when(host, "/healthz", lambda response: response.status_code == 200)
            token = read_local_token(local_mcp_token_file(host_home), home=host_home)
            claimed = await _claim(host, token)
            assert claimed == await _claim(host, token)
            assert claimed.workspace == str(
                (tmp_path / "workspaces" / str(claimed.agent_uuid)).resolve()
            )
            assert await _listed_number(host, claimed.agent_uuid) == str(claimed.agent_alias)
            timeline = f"/api/agents/{claimed.agent_uuid}/timeline?order=desc"
            await _send(host, claimed.agent_uuid, "First message")
            _ = await get_when(host, timeline, lambda page: _shows_exchange(page, "First", 1))

        # A Host restart needs no new claim, token or Bridge.
        async with serve_host():
            _ = await get_when(host, "/healthz", lambda response: response.status_code == 200)
            assert await _claim(host, token) == claimed
            await _send(host, claimed.agent_uuid, "Second message")
            _ = await get_when(host, timeline, lambda page: _shows_exchange(page, "Second", 2))
            shown = await _local_call(
                host,
                token,
                "display_to_user",
                {"caller": str(claimed.agent_uuid), "content": "Explicit local publication"},
            )
            assert shown["content"] == "Explicit local publication"
        assert bridge.returncode is None
    assert _admissions(host_home, claimed) == provider.sent
    assert len(provider.sent) == 2
