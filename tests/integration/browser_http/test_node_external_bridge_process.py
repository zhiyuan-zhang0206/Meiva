"""Exercise the standalone sender against the Host's paired MCP router over HTTP."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.external_bridge.wire import INBOX_HINT, PAIRING_HEADER
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.test_cross_host_inbox_wake import (
    client_call,
    inbound,
    make_bridge,
)
from meiva_meta_harness.cluster.authority.peer_contract.authority_store import AgentAuthorityStore
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    request_digest,
)
from meiva_meta_harness.domain.inbox.sqlite_store import insert_inbound
from meiva_meta_harness.host.net.tests.local_http import serve_asgi
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from tests.integration.browser_http.node_fixture import (
    GATEWAY_TOKEN,
    configure_node,
    get_when,
    lease_fixture_ports,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
)

_OBJ = TypeAdapter(dict[str, object])
_TEST_BEARER = "bridge-" + sha256(b"bridge-client-test").hexdigest()
_CASCADE = "fixture-cascade"
_BINDING = "a" * 32
_PAIRING = "isolated-client-pairing-capability"
_AGENT = str(AGENT)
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
    def __init__(self, ticket: str) -> None:
        self.ticket = ticket
        self.sent: list[str] = []

    async def rpc(self, path: str, headers: dict[str, str], body: dict[str, object]) -> Reply:
        assert headers.get("x-codeium-csrf-token") == self.ticket
        if path.endswith("/GetConversationMetadata"):
            assert body == {"conversationId": _CASCADE}
            return 200, {"trajectoryId": "fixture-trajectory"}
        assert path.endswith("/SendUserCascadeMessage")
        key = body["clientMessageId"]
        assert isinstance(key, str)
        self.sent.append(key)
        return 200, {}


def _register_endpoint(home: Path, port: int, ticket: str) -> None:
    registry = home / ".gemini" / "antigravity" / "daemon" / "hub_fixture.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    _ = registry.write_text(json.dumps({"httpPort": port, "csrfToken": ticket}))


async def _start_bridge(
    home: Path, host_url: str, record: Path, env: dict[str, str], output: BinaryIO
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("meiva-external-bridge")),
        "--mcp-url",
        f"{host_url}/mcp",
        "--token-file",
        str(home / "token"),
        "--pairing-file",
        str(home / "pairing"),
        "--agent-uuid",
        _AGENT,
        "--binding-id",
        _BINDING,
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


def _stage(home: Path) -> Path:
    record = home / _CASCADE / ".system_generated" / "logs" / "transcript_full.jsonl"
    record.parent.mkdir(parents=True)
    record.touch()
    _ = (home / "token").write_text(GATEWAY_TOKEN)
    _ = (home / "pairing").write_text(_PAIRING)
    (home / "sender").mkdir()
    return record


async def _wait_for_ack(mcp: httpx.AsyncClient, scope: dict[str, object]) -> None:
    async with asyncio.timeout(6):
        while True:
            page = await client_call(mcp, "get_inbox", scope)
            payload = _OBJ.validate_python(page["structuredContent"])
            if payload["messages"] == []:
                return
            await asyncio.sleep(0.025)


def _stage_bound_host(home: Path, port: int, record: Path) -> tuple[Path, int]:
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
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
            (_BINDING, sha256(_PAIRING.encode()).digest(), _CASCADE, str(record)),
        )
        request = InboundRequest(
            AGENT,
            OriginPrincipal(f"user:{CLUSTER}"),
            OperationKey("paired-contract"),
            "chat",
            "Pending before Bridge start",
            delivery=InboxDelivery.STEER,
        )
        inbox_id = insert_inbound(conn, request, digest=request_digest(request)).inbox_id
    return config, inbox_id


async def test_standalone_bridge_sends_acks_and_links_a_publication(tmp_path: Path) -> None:
    provider = _App("fixture-ticket")
    bridge_home, host_home = tmp_path / "bridge", tmp_path / "host"
    record = _stage(bridge_home)
    host_port, gateway_port = lease_fixture_ports(2)
    config, inbox_id = _stage_bound_host(host_home, host_port, record)
    url = f"http://127.0.0.1:{gateway_port}"
    scope: dict[str, object] = {"binding_id": _BINDING, "cascade_id": _CASCADE}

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
        httpx.AsyncClient(
            base_url=url, headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"}
        ) as mcp,
    ):
        _ = await get_when(mcp, "/healthz", lambda response: response.status_code == 200)
        page = await client_call(mcp, "get_inbox", scope)
        (pending,) = TypeAdapter(list[dict[str, object]]).validate_python(
            _OBJ.validate_python(page["structuredContent"])["messages"]
        )
        assert pending["id"] == inbox_id
        _register_endpoint(bridge_home, port, provider.ticket)
        start_bridge = partial(_start_bridge, bridge_home, url, record)
        async with serve_fixture(bridge_home, "bridge.log", start_bridge):
            await _wait_for_ack(mcp, scope)
            (key,) = provider.sent
            assert len(key) == 32
            receipt = {"provider": "antigravity", "native_key": key}
            replay = await client_call(
                mcp, "ack_inbox", {**scope, "inbox_ids": [inbox_id], "receipt": receipt}
            )
            assert _OBJ.validate_python(replay["structuredContent"])["already_acked"] is True
            published = await client_call(
                mcp,
                "display_to_user",
                {
                    **scope,
                    "receipt": receipt,
                    "inbox_id": inbox_id,
                    "content": "Provider reply",
                    "operation_key": "paired-reply",
                },
            )
            assert (
                _OBJ.validate_python(published["structuredContent"])["content"] == "Provider reply"
            )


async def _read_hint(sse: httpx.Response) -> None:
    async with asyncio.timeout(2):
        async for line in sse.aiter_lines():
            if line.startswith("data:"):
                assert _OBJ.validate_json(line[5:])["event_type"] == INBOX_HINT
                return
    pytest.fail("The MCP stream closed before its initial inbox hint")


@pytest.mark.parametrize("attached", [False, True])
async def test_inbox_hint_on_reconnect_reads_messages_committed_while_disconnected(
    tmp_path: Path, attached: bool
) -> None:
    host, app = make_bridge(
        tmp_path,
        node="mini",
        now=datetime(2026, 12, 19, tzinfo=UTC),
        attached=attached,
        record_free=not attached,
        bearer_token=_TEST_BEARER,
    )
    scope: dict[str, object] = {"binding_id": _BINDING, "cascade_id": _CASCADE} if attached else {}
    pairing = _PAIRING if attached else None
    headers = {"Authorization": f"Bearer {_TEST_BEARER}"}
    if pairing is not None:
        headers[PAIRING_HEADER] = pairing

    async def page_after_hint(mcp: httpx.AsyncClient, agent_uuid: str) -> list[dict[str, object]]:
        params = {"agent_uuid": agent_uuid, **({"binding_id": _BINDING} if attached else {})}
        async with mcp.stream("GET", "/mcp", params=params) as sse:
            assert sse.status_code == 200
            await _read_hint(sse)
            page = await client_call(mcp, "get_inbox", scope, pairing=pairing)
            return TypeAdapter(list[dict[str, object]]).validate_python(
                _OBJ.validate_python(page["structuredContent"])["messages"]
            )

    with serve_asgi(app) as url:
        async with httpx.AsyncClient(base_url=url, headers=headers) as mcp:
            assert await page_after_hint(mcp, _AGENT) == []
            inbox_id = inbound(host.writes, "between connections")
            (message,) = await page_after_hint(mcp, _AGENT.upper())
            assert message["id"] == inbox_id
