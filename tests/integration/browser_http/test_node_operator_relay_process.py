import asyncio
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import cast
from uuid import UUID

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.incarnation.prior_messages import install_prior_chat_schema
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    OTHER_AGENT,
)
from base.cluster.authority.peer_contract.trust import canonical_json
from base.db.sqlite.write import read_transaction, write_transaction
from tests.integration.browser_http.node_fixture import (
    CLUSTER_TOKEN,
    GATEWAY_TOKEN,
    configure_node,
    get_when,
    operator_cli,
    operator_key,
    serve_fixture,
    start_host,
)
from tests.integration.browser_http.node_operator_fixture import configure_operator_relay

_AGENT_ROUTE = f"/api/agents/{AGENT}"
_NUMBERLESS = UUID("0190a000-0000-7000-8000-0000000000a1")
_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])
_LOST_KEY = operator_key("operator-relay-lost-ack")
_LIVE_AGENTS = "/api/chat/live/agents"
_LIVE_OPERATIONS = (
    "submit",
    "stop",
    "set_chat_visibility",
    "advance_chat_seen",
    "mark_chat_unread",
    "clear_chat_unread",
    "workspace_files",
    "attachments",
    "activity",
)
_LIVE_TARGET = _AGENT_ROUTE


async def _send(client: httpx.AsyncClient, key: str, content: str) -> httpx.Response:
    return await client.post(
        f"{_AGENT_ROUTE}/inbox", json={"operation_key": operator_key(key), "content": content}
    )


async def _scoped_send(
    client: httpx.AsyncClient, key: str, content: str, *, generation: int = 0
) -> httpx.Response:
    return await client.post(
        f"{_LIVE_TARGET}/inbox",
        params={"generation": generation},
        json={"operation_key": key, "content": content},
    )


def timeline_rows(response: httpx.Response) -> list[dict[str, JsonValue]]:
    assert response.status_code == 200, response.text
    return _ROWS.validate_python(_VALUES.validate_json(response.content)["entries"])


class _FaultProxy:
    def __init__(self, host_peer: int) -> None:
        self.lost_attempts = 0
        self.downstream = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{host_peer}", trust_env=False
        )

    async def receive(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            method, route, _ = head.split(b"\r\n", 1)[0].decode().split()
            length = next(
                int(line.split(b":", 1)[1])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            body = await reader.readexactly(length)
            headers = [line.split(b":", 1) for line in head.split(b"\r\n")[1:] if b":" in line]
            bearer = {
                name.decode(): value.strip().decode()
                for name, value in headers
                if name.lower() == b"authorization"
            }
            response = await self.downstream.request(method, route, content=body, headers=bearer)
            if _LOST_KEY.encode() in body:
                self.lost_attempts += 1
                if self.lost_attempts == 1:
                    assert response.status_code == 200
                    return
            writer.write(
                f"HTTP/1.1 {response.status_code} Relayed\r\n"
                f"Content-Length: {len(response.content)}\r\n"
                "Content-Type: application/json\r\nConnection: close\r\n\r\n".encode()
                + response.content
            )
            await writer.drain()
        except httpx.ConnectError:
            writer.write(b"HTTP/1.1 503 Offline\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


async def _verify_peer_denials(peer: httpx.AsyncClient) -> None:
    member = {"Authorization": f"Bearer {CLUSTER_TOKEN}"}

    def call(ingress: str, agent: str, generation: int, action: str) -> bytes:
        return canonical_json(
            {
                "ingress": ingress,
                "agent": agent,
                "generation": generation,
                "action": action,
                "values": {
                    "agent": agent,
                    "content": "outside the cluster boundary",
                    "operation_key": "must-never-commit",
                },
            }
        )

    path = "/host-local/operator-peer"
    body = call("air", str(AGENT), 0, "send")
    assert (await peer.post(path, content=body)).status_code == 401
    wrong = {"Authorization": "Bearer not-the-cluster-token-not-the-cluster-token"}
    assert (await peer.post(path, content=body, headers=wrong)).status_code == 401
    outsider = call("stranger", str(AGENT), 0, "send")
    assert (await peer.post(path, content=outsider, headers=member)).status_code == 403
    unknown = await peer.post(
        path, content=call("air", str(OTHER_AGENT), 0, "send"), headers=member
    )
    assert unknown.status_code == 200 and unknown.json()["status"] == 404
    moved = await peer.post(path, content=call("air", str(AGENT), 1, "send"), headers=member)
    assert moved.status_code == 200 and moved.json()["status"] == 409


async def _verify_cancel(client: httpx.AsyncClient, timeline: str) -> None:
    posted = await _send(client, "operator-relay-cancel", "wait")
    assert posted.status_code == 200
    inbox_id = _VALUES.validate_json(posted.content)["inbox_id"]
    _ = await get_when(
        client,
        timeline,
        lambda r: any(
            entry["inbox_id"] == inbox_id and entry["status"] == "running"
            for entry in timeline_rows(r)
        ),
    )
    recent = await client.get(timeline, params={"order": "desc", "limit": 1})
    [latest] = timeline_rows(recent)
    assert latest["inbox_id"] == inbox_id and latest["input_source"] == "operator"
    assert _VALUES.validate_json(recent.content)["next_before_id"] == inbox_id
    older = await client.get(
        f"{_LIVE_TARGET}/timeline?order=desc&generation=0&before_id={inbox_id}"
    )
    [prior] = timeline_rows(older)
    assert prior["input"] == "delivered once" and prior["input_source"] == "operator"
    assert _VALUES.validate_json(older.content)["next_before_id"] is None

    stop = f"{_LIVE_TARGET}/turns/{inbox_id}/cancel?generation=0"
    assert (await client.post(stop, json={"generation": 1})).status_code == 409
    cancelled = await client.post(stop, json={"generation": 0})
    assert cancelled.status_code == 200, cancelled.text
    assert _VALUES.validate_json(cancelled.content)["cancel_requested"] is True


def _assert_live(response: httpx.Response, *, alias: str | None = "42") -> None:
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    (row,) = _ROWS.validate_python(_VALUES.validate_json(response.content)["agents"])
    assert (
        row.items()
        >= {
            "agent": str(AGENT),
            "alias": alias,
            "generation": 0,
            "harness": "claude_code",
            "node": "mini",
            "status": "idling",
            "capabilities": dict.fromkeys(_LIVE_OPERATIONS, True),
        }.items()
    )


async def _assert_lost_ack(client: httpx.AsyncClient, timeline: str, proxy: _FaultProxy) -> None:
    _ = await get_when(client, timeline, lambda r: r.status_code == 200)
    _assert_live(await client.get(_LIVE_AGENTS))
    dropped = await _scoped_send(client, _LOST_KEY, "delivered once")
    assert dropped.status_code == 503
    _ = await get_when(
        client,
        timeline,
        lambda r: any(
            e["status"] == "completed" and e["input"] == "delivered once" for e in timeline_rows(r)
        ),
    )
    assert proxy.lost_attempts == 1
    await _verify_peer_denials(proxy.downstream)
    assert len(timeline_rows(await client.get(timeline))) == 1


async def _assert_explicit_replay(
    client: httpx.AsyncClient, timeline: str, proxy: _FaultProxy
) -> None:
    _ = await get_when(client, timeline, lambda r: r.status_code == 200)
    assert proxy.lost_attempts == 1
    replayed = await _scoped_send(client, _LOST_KEY, "delivered once")
    assert replayed.status_code == 200
    receipt = _VALUES.validate_json(replayed.content)
    assert receipt["inserted"] is False and proxy.lost_attempts == 2
    assert len(timeline_rows(await client.get(timeline))) == 1
    assert (await _scoped_send(client, _LOST_KEY, "different")).status_code == 409

    await _verify_cancel(client, timeline)


async def test_operator_relay_real_nodes_drop_ack_cold_retry_and_cancel(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    origin_port, host_port, origin_peer, host_peer, proxy_port, gateway_port = tuple(
        unused_tcp_port_factory() for _ in range(6)
    )
    origin, host = configure_operator_relay(
        source, target, origin_port, host_port, origin_peer, host_peer, proxy_port
    )
    proxy = _FaultProxy(host_peer)
    relay = await asyncio.start_server(proxy.receive, "127.0.0.1", proxy_port)
    receiver = partial(start_host, target, host)
    ingress = partial(start_host, source, origin, browser_port=gateway_port)
    timeline = f"{_AGENT_ROUTE}/timeline"
    async with (
        relay,
        proxy.downstream,
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as client,
    ):
        async with serve_fixture(source, "ingress.log", ingress):
            _ = await get_when(client, "/api/agents", lambda r: r.status_code == 200)
            assert (await _send(client, "offline-before-start", "not delivered")).status_code == 503
            assert (await client.get(timeline)).status_code == 503
            assert (await client.get(_LIVE_AGENTS)).json() == {
                "agents": [],
                "incomplete_nodes": ["mini"],
            }

        async with (
            serve_fixture(target, "host.log", receiver),
            serve_fixture(source, "ingress.log", ingress),
        ):
            await _assert_lost_ack(client, timeline, proxy)

        async with serve_fixture(target, "host.log", receiver):
            assert proxy.lost_attempts == 1
            async with serve_fixture(source, "ingress.log", ingress):
                await _assert_explicit_replay(client, timeline, proxy)

    assert not (source / "state" / "agents" / str(AGENT)).exists()
    db = target / "state" / "agents" / str(AGENT) / "agent.db"
    with read_transaction(db, timeout_s=3) as conn:
        (count,) = cast(tuple[int], conn.execute("SELECT count(*) FROM host_inbox").fetchone())
        assert count == 2


async def test_ls_on_one_host_lists_every_peer_agent_with_or_without_a_number(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    # Real `/host-local/roster` rows from host B travel through `/host-local/operator-peer-agents`:
    # one with the integer number 42 and one with no number (`alias: null`). `meiva agents ls`
    # on host A lists both, and `--query 42` finds the numbered one.
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    origin_port, host_port, origin_peer, host_peer, gateway_port = tuple(
        unused_tcp_port_factory() for _ in range(5)
    )
    origin, host = configure_operator_relay(
        source,
        target,
        origin_port,
        host_port,
        origin_peer,
        host_peer,
        host_peer,
        numberless=_NUMBERLESS,
    )
    gateway = f"http://127.0.0.1:{gateway_port}"
    operator = {"url": gateway, "token_file": str(source / "gateway-token")}
    _ = (source / "operator.json").write_text(json.dumps(operator), encoding="utf-8")
    async with (
        httpx.AsyncClient(
            base_url=gateway, headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"}, trust_env=False
        ) as client,
        serve_fixture(target, "host.log", partial(start_host, target, host)),
        serve_fixture(
            source, "ingress.log", partial(start_host, source, origin, browser_port=gateway_port)
        ),
    ):
        _ = await get_when(client, f"{_AGENT_ROUTE}/timeline", lambda r: r.status_code == 200)
        code, out, error = await operator_cli(source, "ls")
        assert (code, error) == (0, ""), out
        assert sorted(out.splitlines()[1:]) == [
            f"-\t{_NUMBERLESS}\tmini\tclaude_code\tyes\t-",
            f"42\t{AGENT}\tmini\tclaude_code\tyes\t-",
        ]
        code, out, error = await operator_cli(source, "ls", "--query", "42")
        assert (code, error) == (0, ""), out
        assert out.splitlines()[1:] == [f"42\t{AGENT}\tmini\tclaude_code\tyes\t-"]


@pytest.mark.parametrize("legacy_aliases", [False, True], ids=["signed-birth", "original-alias"])
async def test_operator_live_agents_reports_the_full_capabilities_without_grants(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int], legacy_aliases: bool
) -> None:
    home = tmp_path.resolve()
    operator_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(
        home, operator_port, legacy_aliases=legacy_aliases, birth=not legacy_aliases
    )
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}", trust_env=False, timeout=10
        ) as client,
    ):
        _ = await get_when(client, _LIVE_AGENTS, lambda response: response.status_code == 401)
        client.headers["Authorization"] = f"Bearer {GATEWAY_TOKEN}"
        _assert_live(
            await get_when(client, _LIVE_AGENTS, lambda response: response.status_code == 200),
            alias="42" if legacy_aliases else None,
        )
        assert (await client.get("/api/chat/agents")).status_code == 404
        if not legacy_aliases:
            assert (await client.get("/api/agents/42/timeline")).status_code == 404
        assert (await client.get(f"{_LIVE_TARGET}/timeline?generation=1")).status_code == 409
        assert (
            await _scoped_send(client, operator_key("stale-scope"), "must be refused", generation=1)
        ).status_code == 409
        rejected = await _scoped_send(client, "before-admission", "")
        assert rejected.status_code == 422
        assert rejected.headers["X-Meiva-Inbox-Disposition"] == "rejected-before-admission"
        assert timeline_rows(await client.get(f"{_LIVE_TARGET}/timeline?generation=0")) == []
        assert (await client.post(_LIVE_AGENTS)).status_code == 405
        assert (
            await _send(client, "local-signed-capability", "runnable target")
        ).status_code == 200


async def _next_event(lines: AsyncIterator[str]) -> tuple[str, dict[str, JsonValue]]:
    async for line in lines:
        if line.startswith("event: "):
            body = await anext(lines)
            assert body.startswith("data: ")
            return line.removeprefix("event: "), _VALUES.validate_json(body.removeprefix("data: "))
    raise AssertionError("Live Chat stream closed before the expected event")


async def _assert_visible_provider_chunks(lines: AsyncIterator[str]) -> None:
    name, body = await _next_event(lines)
    assert name == "timeline_head"
    for index, text in enumerate(("first ", "second")):
        while name == "timeline_head":
            assert body == {"kind": "timeline_head"}
            name, body = await _next_event(lines)
        assert name == "runtime_draft"
        assert body == {
            "kind": "runtime_draft",
            "inbox_id": "1",
            "block": 1,
            "index": index,
            "text": text,
        }
        if index == 0:
            name, body = await _next_event(lines)


async def test_live_chat_stream_forwards_only_scoped_provider_drafts(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = (tmp_path / "source").resolve(), (tmp_path / "target").resolve()
    source.mkdir()
    target.mkdir()
    origin_port, host_port, origin_peer, host_peer, source_gateway, target_gateway = (
        unused_tcp_port_factory() for _ in range(6)
    )
    origin, host = configure_operator_relay(
        source, target, origin_port, host_port, origin_peer, host_peer, host_peer
    )
    async with (
        serve_fixture(
            source,
            "source-runner.log",
            partial(start_host, source, origin, browser_port=source_gateway),
        ),
        serve_fixture(
            target,
            "target-runner.log",
            partial(start_host, target, host, browser_port=target_gateway),
        ),
        httpx.AsyncClient(trust_env=False, timeout=10) as client,
    ):
        await _exercise_live_chat(client, source_gateway, target_gateway, target)


async def _exercise_live_chat(
    client: httpx.AsyncClient, source_gateway: int, target_gateway: int, target: Path
) -> None:
    ingress = f"http://127.0.0.1:{source_gateway}"
    host = f"http://127.0.0.1:{target_gateway}"
    watch = f"{_AGENT_ROUTE}/stream?generation=0"
    await _authorize_live_chat(client, ingress, watch)
    async with client.stream("GET", f"{ingress}{watch}") as remote:
        assert remote.status_code == 200
        assert remote.headers["cache-control"] == "no-store, no-transform"
        assert remote.headers["x-accel-buffering"] == "no"
        remote_lines = remote.aiter_lines()
        assert (await _next_event(remote_lines))[0] == "reset"
        async with client.stream("GET", f"{host}{watch}") as local:
            local_lines = local.aiter_lines()
            assert (await _next_event(local_lines))[0] == "reset"
            reply = await client.post(
                f"{ingress}{_AGENT_ROUTE}/inbox?generation=0",
                json={
                    "operation_key": "node-send-v2:00000000-0000-4000-a000-00000000f011",
                    "content": "fixture stream reply",
                },
            )
            assert reply.status_code == 200, reply.text
            await _assert_visible_provider_chunks(local_lines)
            await _assert_visible_provider_chunks(remote_lines)
            before = timeline_rows(
                await client.get(f"{ingress}{_AGENT_ROUTE}/timeline?generation=0")
            )
            assert before[0]["reply"] is None and before[0]["status"] == "running"
            private_work = str(before[0]["work_items"])
            assert "private plan" in private_work and "private child" not in private_work
            await _assert_queued_live_head(client, ingress, host, local_lines, remote_lines)
        await _release_reconnected_stream(client, host, watch, target, remote_lines)
    settled = await get_when(
        client,
        f"{ingress}{_AGENT_ROUTE}/timeline?generation=0",
        lambda response: (
            response.is_success
            and len(rows := timeline_rows(response)) == 2
            and rows[0]["reply"] == "first second"
        ),
    )
    assert len(timeline_rows(settled)) == 2


async def _release_reconnected_stream(
    client: httpx.AsyncClient,
    host: str,
    watch: str,
    target: Path,
    remote_lines: AsyncIterator[str],
) -> None:
    async with client.stream("GET", f"{host}{watch}") as reconnected:
        local_lines = reconnected.aiter_lines()
        assert (await _next_event(local_lines))[0] == "reset"
        (workspace_dir,) = (target / ".claude" / "projects").iterdir()
        (workspace_dir / "release-stream-fixture").touch()
        assert (await _next_event(local_lines))[0] == "timeline_head"
    assert (await _next_event(remote_lines))[0] == "timeline_head"


async def _assert_queued_live_head(
    client: httpx.AsyncClient,
    ingress: str,
    host: str,
    local_lines: AsyncIterator[str],
    remote_lines: AsyncIterator[str],
) -> None:
    queued_key = operator_key("enqueue behind active provider")
    queued = await client.post(
        f"{host}{_AGENT_ROUTE}/inbox?generation=0",
        json={"operation_key": queued_key, "content": "second tab message"},
    )
    assert queued.status_code == 200, queued.text
    assert (await _next_event(local_lines))[0] == "timeline_head"
    assert (await _next_event(remote_lines))[0] == "timeline_head"
    busy = timeline_rows(await client.get(f"{ingress}{_AGENT_ROUTE}/timeline?generation=0"))
    assert [entry["status"] for entry in busy] == ["running", "received"]
    assert busy[1]["browser_send_id"] == queued_key.replace("node-send-v2:", "web-send:")


async def _authorize_live_chat(client: httpx.AsyncClient, ingress: str, watch: str) -> None:
    roster = f"{ingress}{_LIVE_AGENTS}"
    _ = await get_when(client, roster, lambda response: response.status_code == 401)
    assert (await client.get(f"{ingress}{watch}")).status_code == 401
    client.headers["Authorization"] = f"Bearer {GATEWAY_TOKEN}"
    _ = await get_when(
        client,
        roster,
        lambda response: (
            response.status_code == 200 and bool(_VALUES.validate_json(response.content)["agents"])
        ),
    )
    assert (await client.get(f"{ingress}{_AGENT_ROUTE}/stream?generation=1")).status_code == 409
    assert (
        await client.get(f"{ingress}/api/agents/{OTHER_AGENT}/stream?generation=0")
    ).status_code == 404


async def _assert_workspace_read(client: httpx.AsyncClient, workspace: Path) -> None:
    root = f"{_AGENT_ROUTE}/workspace"
    to_user = f"{root}/to-user?generation=0"
    doc = workspace / "to_user.md"
    for content in ("first context", "updated context", ""):
        _ = doc.write_text(content)
        response = await client.get(to_user)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        data = _VALUES.validate_json(response.content)
        assert data["content"] == content
        instant = data["modified_at"]
        assert isinstance(instant, str) and datetime.fromisoformat(
            instant
        ).utcoffset() == timedelta(0)
    assert (await client.get(to_user + "&file=unapproved")).status_code == 400
    assert (await client.get(f"{root}/ongoing?generation=0")).status_code == 422
    assert (await client.get(f"{root}/other?generation=0")).status_code == 422
    assert (await client.get(f"{root}/to-user?generation=1")).status_code == 409
    assert (
        await client.get(to_user, headers={"Authorization": "Bearer forbidden"})
    ).status_code == 401
    target = workspace / "other.md"
    _ = target.write_text("target")
    doc.unlink()
    doc.symlink_to(target)
    assert (await client.get(to_user)).status_code == 503


async def test_workspace_documents_follow_the_host_without_grants(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    origin_port, host_port, origin_peer, host_peer, gateway_port = (
        unused_tcp_port_factory() for _ in range(5)
    )
    origin, host = configure_operator_relay(
        source,
        target,
        origin_port,
        host_port,
        origin_peer,
        host_peer,
        host_peer,
    )
    ingress = partial(start_host, source, origin, browser_port=gateway_port)
    receiver = partial(start_host, target, host)
    document = f"{_AGENT_ROUTE}/workspace/to-user?generation=0"
    async with (
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            trust_env=False,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        ) as client,
    ):
        async with serve_fixture(source, "ingress.log", ingress):
            _ = await get_when(client, "/api/agents", lambda r: r.status_code == 200)
            assert (await client.get(document)).status_code == 503
        async with (
            serve_fixture(source, "ingress.log", ingress),
            serve_fixture(target, "host.log", receiver),
        ):
            _ = await get_when(client, document, lambda r: r.status_code == 200)
            await _assert_workspace_read(client, target / "workspace")


async def test_workspace_documents_allow_local_reads_without_a_peer(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, host_port)
    _ = (home / "workspace" / "to_user.md").write_text("local working document")
    document = f"{_AGENT_ROUTE}/workspace/to-user?generation=0"
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            trust_env=False,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        ) as client,
    ):
        reply = await get_when(client, document, lambda r: r.status_code == 200)
        assert _VALUES.validate_json(reply.content)["content"] == "local working document"
        rows = _ROWS.validate_python((await client.get(_LIVE_AGENTS)).json()["agents"])
        assert [row["agent"] for row in rows] == [str(AGENT)]


async def _assert_prior_pages(
    client: httpx.AsyncClient, database: Path, messages: list[dict[str, str]]
) -> None:
    newest = f"{_AGENT_ROUTE}/timeline?order=desc&limit=1&generation=0"
    empty = _VALUES.validate_json((await client.get(newest)).content)
    assert empty == {"entries": [], "next_before_id": None, "prior_messages": messages}
    unscoped = _VALUES.validate_json((await client.get(f"{_AGENT_ROUTE}/timeline")).content)
    assert "prior_messages" not in unscoped
    assert (await client.get(newest.replace("generation=0", "generation=1"))).status_code == 409

    for index in range(2):
        sent = await _scoped_send(client, operator_key(f"new-{index}"), f"new message {index}")
        assert sent.status_code == 200
    first = _VALUES.validate_json((await client.get(newest)).content)
    marker = first["next_before_id"]
    assert marker is not None and "prior_messages" not in first
    oldest = _VALUES.validate_json((await client.get(f"{newest}&before_id={marker}")).content)
    assert oldest["next_before_id"] is None and oldest["prior_messages"] == messages
    asc = f"{_AGENT_ROUTE}/timeline?order=asc&after_id=0&limit=1&generation=0"
    assert _VALUES.validate_json((await client.get(asc)).content)["prior_messages"] == messages

    await _assert_prior_custody(client, database, f"{newest}&before_id={marker}", oldest)


async def _assert_prior_custody(
    client: httpx.AsyncClient, database: Path, route: str, oldest: dict[str, JsonValue]
) -> None:
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE host_prior_chat_messages SET content = content || 'x' "
            "WHERE agent = ? AND generation = 0 AND position = 1",
            (str(AGENT),),
        )
    too_large = _VALUES.validate_json((await client.get(route)).content)
    assert "prior_messages" not in too_large and too_large["next_before_id"] is None
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE host_prior_chat_messages SET agent = ?, content = substr(content, 1, 512) "
            "WHERE agent = ? AND generation = 0",
            (str(OTHER_AGENT), str(AGENT)),
        )
    outside_scope = _VALUES.validate_json((await client.get(route)).content)
    assert "prior_messages" not in outside_scope and outside_scope["next_before_id"] is None
    assert (
        _ROWS.validate_python(outside_scope["entries"])[0]["inbox_id"]
        == _ROWS.validate_python(oldest["entries"])[0]["inbox_id"]
    )
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE host_prior_chat_messages SET agent = ?, position = position + 4096 "
            "WHERE agent = ? AND generation = 0",
            (str(AGENT), str(OTHER_AGENT)),
        )
    invalid = _VALUES.validate_json((await client.get(route)).content)
    assert "prior_messages" not in invalid and invalid["next_before_id"] is None


def seed_prior_chat(database: Path, messages: list[dict[str, str]]) -> None:
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        install_prior_chat_schema(conn)
        _ = conn.executemany(
            "INSERT INTO host_prior_chat_messages "
            "(agent, generation, position, id, role, content, created_at) "
            "VALUES (?, 0, ?, ?, ?, ?, ?)",
            [
                (str(AGENT), pos, row["id"], row["role"], row["content"], row["created_at"])
                for pos, row in enumerate(messages, start=1)
            ],
        )


async def _assert_prior_pagination(client: httpx.AsyncClient, database: Path) -> None:
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute("DELETE FROM host_prior_chat_messages WHERE agent = ?", (str(AGENT),))
        _ = conn.execute(
            "INSERT INTO host_prior_chat_messages "
            "(agent, generation, position, id, role, content, created_at) "
            "WITH RECURSIVE rows(position) AS (VALUES (1) UNION ALL "
            "SELECT position + 1 FROM rows WHERE position < 10050) "
            "SELECT ?, 0, position, printf('%064x', position), 'user', "
            "printf('%0512d', position), '2026-12-13T00:00:00Z' FROM rows",
            (str(AGENT),),
        )
    route = f"{_AGENT_ROUTE}/timeline?order=desc&generation=0&limit=1"
    first = _VALUES.validate_json((await client.get(f"{route}&before_prior_id=latest")).content)
    assert "prior_messages" not in first and first["next_before_id"] is not None
    oldest = await client.get(f"{route}&before_id={first['next_before_id']}&before_prior_id=latest")
    page = _VALUES.validate_json(oldest.content)
    initial = page["next_before_prior_id"]
    assert isinstance(initial, str) and page["next_before_id"] is None
    assert "prior_messages" not in _VALUES.validate_json(
        (await client.get(f"{route}&before_id={first['next_before_id']}")).content
    )
    seen: list[JsonValue] = []
    while True:
        rows = _ROWS.validate_python(page["prior_messages"])
        assert 0 < len(rows) <= 64
        for row in reversed(rows):
            seen.append(row["id"])
        cursor = page["next_before_prior_id"]
        if cursor is None:
            break
        assert isinstance(cursor, str)
        page = _VALUES.validate_json(
            (await client.get(f"{route}&before_prior_id={cursor}")).content
        )
        assert page["entries"] == [] and page["next_before_id"] is None
    assert seen == [f"{index:064x}" for index in range(10050, 0, -1)]
    assert (await client.get(f"{route}&before_id=1&before_prior_id={initial}")).status_code == 400
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE host_prior_chat_messages SET id = printf('%064x', 10051) "
            "WHERE agent = ? AND position = 10050",
            (str(AGENT),),
        )
    stale = await client.get(f"{route}&before_prior_id={initial}")
    assert (
        stale.status_code == 409
        and _VALUES.validate_json(stale.content)["code"] == "prior_cursor_stale"
    )


async def test_operator_prior_chat_attaches_only_at_start_of_the_scoped_timeline(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    origin_port, host_port, origin_peer, host_peer, gateway_port = (
        unused_tcp_port_factory() for _ in range(5)
    )
    origin, host = configure_operator_relay(
        source,
        target,
        origin_port,
        host_port,
        origin_peer,
        host_peer,
        host_peer,
    )
    database = target / "state" / "agents" / str(AGENT) / "agent.db"
    first = datetime(2026, 12, 13, tzinfo=UTC)
    messages = [
        {
            "id": f"{index:064x}",
            "role": "user" if index % 2 == 0 else "assistant",
            "content": f"prior Markdown **{index}**".ljust(512, "x"),
            "created_at": (first + timedelta(seconds=index)).isoformat(),
        }
        for index in range(4096)
    ]
    async with (
        serve_fixture(
            source, "ingress.log", partial(start_host, source, origin, browser_port=gateway_port)
        ),
        serve_fixture(target, "receiver.log", partial(start_host, target, host)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            trust_env=False,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        ) as client,
    ):
        newest = f"{_AGENT_ROUTE}/timeline?order=desc&limit=1&generation=0"
        empty = await get_when(client, newest, lambda r: r.status_code == 200)
        assert _VALUES.validate_json(empty.content) == {"entries": [], "next_before_id": None}
        seed_prior_chat(database, messages)
        assert (
            await client.get(newest, headers={"Authorization": "Bearer forbidden"})
        ).status_code == 401
        await _assert_prior_pages(client, database, messages)
        await _assert_prior_pagination(client, database)
