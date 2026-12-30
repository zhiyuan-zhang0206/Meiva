import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.paths import agent_workspace_path
from mmhr.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from mmhr.domain.peer_contract.trust import canonical_json
from mmhr.domain.timeline.visibility import evaluate_assistant_payload_visibility
from mmhr.fleet.user.roster_stream import ROSTER_STREAM_PEER_PATH
from mmhr.storage.schemas.agent import AGENT_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    LIVE_LIST,
    agent_list_when,
    configure_node,
    get_when,
    read_agent_list,
    serve_fixture,
    start_host,
    user_cli,
    user_key,
    write_user_cli_home,
)
from tests.integration.browser_http.node_user_fixture import configure_user_relay

_AGENT_ROUTE = f"/api/agents/{AGENT}"
_NUMBERLESS = UUID("0190a000-0000-7000-8000-0000000000a1")
_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])
_LOST_KEY = user_key("user-relay-lost-ack")
_LIVE_OPERATIONS = ("stop", "workspace_files", "attachments")
_LIVE_TARGET = _AGENT_ROUTE


async def _send(client: httpx.AsyncClient, key: str, content: str) -> httpx.Response:
    return await client.post(
        f"{_AGENT_ROUTE}/inbox", json={"operation_key": user_key(key), "content": content}
    )


async def _scoped_send(client: httpx.AsyncClient, key: str, content: str) -> httpx.Response:
    return await client.post(
        f"{_LIVE_TARGET}/inbox",
        json={"operation_key": key, "content": content},
    )


def timeline_rows(response: httpx.Response) -> list[dict[str, JsonValue]]:
    assert response.status_code == 200, response.text
    return _ROWS.validate_python(_VALUES.validate_json(response.content)["items"])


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
            if route == ROSTER_STREAM_PEER_PATH:
                await self._relay_stream(writer, route, body, bearer)
                return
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

    async def _relay_stream(
        self, writer: asyncio.StreamWriter, route: str, body: bytes, headers: dict[str, str]
    ) -> None:
        """A held reply has no end to wait for: pass each chunk on as it comes."""
        async with self.downstream.stream("POST", route, content=body, headers=headers) as reply:
            writer.write(
                f"HTTP/1.1 {reply.status_code} Relayed\r\n"
                "Content-Type: text/event-stream\r\nConnection: close\r\n\r\n".encode()
            )
            with suppress(ConnectionError, httpx.TransportError):
                async for chunk in reply.aiter_raw():
                    writer.write(chunk)
                    await writer.drain()


async def _verify_peer_denials(peer: httpx.AsyncClient) -> None:
    member = {"Authorization": f"Bearer {HOST_TOKEN}"}

    def call(ingress: str, agent: str, action: str) -> bytes:
        return canonical_json(
            {
                "ingress": ingress,
                "agent": agent,
                "action": action,
                "values": {
                    "agent": agent,
                    "content": "outside the cluster boundary",
                    "operation_key": "must-never-commit",
                },
            }
        )

    path = "/host-local/user-peer"
    body = call("air", str(AGENT), "send")
    assert (await peer.post(path, content=body)).status_code == 401
    wrong = {"Authorization": "Bearer not-the-cluster-token-not-the-cluster-token"}
    assert (await peer.post(path, content=body, headers=wrong)).status_code == 401
    outsider = call("stranger", str(AGENT), "send")
    assert (await peer.post(path, content=outsider, headers=member)).status_code == 403
    unknown = await peer.post(path, content=call("air", str(OTHER_AGENT), "send"), headers=member)
    assert unknown.status_code == 200 and unknown.json()["status"] == 404


async def _verify_cancel(client: httpx.AsyncClient, timeline: str) -> None:
    posted = await _send(client, "user-relay-cancel", "wait")
    assert posted.status_code == 200
    inbox_id = _VALUES.validate_json(posted.content)["inbox_id"]
    _ = await get_when(
        client,
        timeline,
        lambda r: (
            r.is_success
            and _VALUES.validate_json(r.content)["active_turn_id"] is not None
            and any(
                e["inbox_id"] == inbox_id and e["status"] == "pending" for e in timeline_rows(r)
            )
        ),
    )
    recent = await client.get(timeline)
    users = [item for item in timeline_rows(recent) if item["kind"] == "user_message"]
    latest = users[-1]
    assert latest["inbox_id"] == inbox_id and latest["source"] == "user"
    before_seq = str(latest["seq"])
    older = await client.get(f"{_LIVE_TARGET}/timeline", params={"before_seq": before_seq})
    prior_items = timeline_rows(older)
    assert any(
        item["kind"] == "user_message"
        and item["payload"] == "delivered once"
        and item["source"] == "user"
        for item in prior_items
    )
    assert _VALUES.validate_json(older.content)["next_before_seq"] is None

    turn = _VALUES.validate_json(recent.content)["active_turn_id"]
    assert isinstance(turn, str)
    stop = f"{_LIVE_TARGET}/turns/{turn}/cancel"
    cancelled = await client.post(stop)
    assert cancelled.status_code == 200, cancelled.text
    assert _VALUES.validate_json(cancelled.content)["cancel_requested"] is True


def _assert_live(response: httpx.Response, *, alias: str | None = "42") -> None:
    assert response.status_code == 200
    (row,) = _ROWS.validate_python(_VALUES.validate_json(response.content)["agents"])
    assert (
        row.items()
        >= {
            "agent": str(AGENT),
            "alias": alias,
            "harness": "claude_code",
            "node": "mini",
            "status": "idling",
            "capabilities": dict.fromkeys(_LIVE_OPERATIONS, True),
        }.items()
    )


async def _assert_lost_ack(client: httpx.AsyncClient, timeline: str, proxy: _FaultProxy) -> None:
    _ = await get_when(client, timeline, lambda r: r.status_code == 200)
    _assert_live(
        await agent_list_when(
            client, lambda r: bool(_VALUES.validate_json(r.content)["agents"]), hosts=2
        )
    )
    dropped = await _scoped_send(client, _LOST_KEY, "delivered once")
    assert dropped.status_code == 503
    _ = await get_when(
        client,
        timeline,
        lambda r: any(
            e["kind"] == "user_message"
            and e["status"] == "completed"
            and e["payload"] == "delivered once"
            for e in timeline_rows(r)
        ),
    )
    assert proxy.lost_attempts == 1
    await _verify_peer_denials(proxy.downstream)
    user_items = [
        e for e in timeline_rows(await client.get(timeline)) if e["kind"] == "user_message"
    ]
    assert len(user_items) == 1


async def _assert_explicit_replay(
    client: httpx.AsyncClient, timeline: str, proxy: _FaultProxy
) -> None:
    _ = await get_when(client, timeline, lambda r: r.status_code == 200)
    assert proxy.lost_attempts == 1
    replayed = await _scoped_send(client, _LOST_KEY, "delivered once")
    assert replayed.status_code == 200
    receipt = _VALUES.validate_json(replayed.content)
    assert receipt["inserted"] is False and proxy.lost_attempts == 2
    user_items = [
        e for e in timeline_rows(await client.get(timeline)) if e["kind"] == "user_message"
    ]
    assert len(user_items) == 1
    assert (await _scoped_send(client, _LOST_KEY, "different")).status_code == 409

    await _verify_cancel(client, timeline)


async def test_user_relay_real_nodes_drop_ack_cold_retry_and_cancel(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    origin_port, host_port, origin_peer, host_peer, proxy_port, gateway_port = tuple(
        unused_tcp_port_factory() for _ in range(6)
    )
    origin, host = configure_user_relay(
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
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as client,
    ):
        async with serve_fixture(source, "ingress.log", ingress):
            _ = await get_when(client, "/api/agents", lambda r: r.status_code == 200)
            assert (await _send(client, "offline-before-start", "not delivered")).status_code == 503
            assert (await client.get(timeline)).status_code == 503
            assert (await read_agent_list(client, hosts=2)).json() == {
                "agents": [],
                "unavailable_hosts": ["mini"],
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
    with AGENT_DB.read(db, timeout_s=3) as conn:
        inputs = conn.execute(
            "SELECT content FROM host_inbox WHERE principal = ? ORDER BY id",
            (f"user:{CLUSTER}",),
        ).fetchall()
    assert inputs == [("delivered once",), ("wait",)]


async def test_ls_on_one_host_lists_every_peer_agent_with_or_without_an_alias(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    origin_port, host_port, origin_peer, host_peer, gateway_port = tuple(
        unused_tcp_port_factory() for _ in range(5)
    )
    origin, host = configure_user_relay(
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
    write_user_cli_home(source, gateway_port)
    async with (
        httpx.AsyncClient(
            base_url=gateway, headers={"Authorization": f"Bearer {HOST_TOKEN}"}, trust_env=False
        ) as client,
        serve_fixture(target, "host.log", partial(start_host, target, host)),
        serve_fixture(
            source, "ingress.log", partial(start_host, source, origin, browser_port=gateway_port)
        ),
    ):
        _ = await get_when(client, f"{_AGENT_ROUTE}/timeline", lambda r: r.status_code == 200)
        code, out, error = await user_cli(source, "agents", "ls")
        assert (code, error) == (0, ""), out
        assert str(AGENT) in out and str(_NUMBERLESS) in out
        code, out, error = await user_cli(source, "agents", "ls", "--query", "42")
        assert (code, error) == (0, ""), out
        assert str(AGENT) in out and str(_NUMBERLESS) not in out
        # The page drops its optimistic row when the list of the Host that wrote it gets this far.
        renamed = await client.post(f"{_AGENT_ROUTE}/label", json={"label": "renamed"})
        assert renamed.status_code == 200, renamed.text
        assert _VALUES.validate_python(renamed.json()["applied"])["node"] == "mini"


@pytest.mark.parametrize("numbered", [False, True], ids=["claimed", "recorded"])
async def test_user_live_agents_reports_the_full_capabilities_without_grants(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int], numbered: bool
) -> None:
    home = tmp_path.resolve()
    user_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, user_port, numbered=numbered)
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}", trust_env=False, timeout=10
        ) as client,
    ):
        _ = await agent_list_when(client, lambda response: response.status_code == 401)
        client.headers["Authorization"] = f"Bearer {HOST_TOKEN}"
        # A Host alone gives its shown Agent the first alias by itself.
        alias = "42" if numbered else "1"
        _assert_live(
            await agent_list_when(
                client,
                lambda r: r.status_code == 200 and f'"alias":"{alias}"' in r.text,
            ),
            alias=alias,
        )
        assert (await client.get("/api/chat/agents")).status_code == 404
        if not numbered:
            assert (await client.get("/api/agents/42/timeline")).status_code == 404
        rejected = await _scoped_send(client, "before-admission", "")
        assert rejected.status_code == 422
        assert rejected.headers["X-Meiva-Inbox-Disposition"] == "rejected-before-admission"
        assert "needs text or an attached file" in rejected.text
        assert timeline_rows(await client.get(f"{_LIVE_TARGET}/timeline")) == []
        assert (await client.post(LIVE_LIST)).status_code == 405
        assert (
            await _send(client, "local-signed-capability", "runnable target")
        ).status_code == 200


async def _next_event(lines: AsyncIterator[str]) -> tuple[str, dict[str, JsonValue]]:
    event_name: str | None = None
    async for line in lines:
        if line.startswith("event: "):
            event_name = line.removeprefix("event: ")
        elif line.startswith("data: ") and event_name is not None:
            payload = _VALUES.validate_json(line.removeprefix("data: "))
            name = event_name
            event_name = None
            return name, payload
    raise AssertionError("Live Chat stream closed before the expected event")


async def _wait_for_upsert_item(
    lines: AsyncIterator[str], predicate: Callable[[dict[str, JsonValue]], bool]
) -> dict[str, JsonValue]:
    while True:
        name, data = await _next_event(lines)
        if name == "item_upsert":
            item = _VALUES.validate_python(data["item"])
            if predicate(item):
                return item


def _item_visibility(item: dict[str, JsonValue]) -> tuple[str, bool]:
    meta = item.get("meta")
    reply_mode = meta.get("reply_mode") if isinstance(meta, dict) else None
    non_human = meta.get("non_human_wake") if isinstance(meta, dict) else False
    explicit = meta.get("explicit_visibility") if isinstance(meta, dict) else False
    source = item.get("source")
    payload = item.get("payload")
    if not isinstance(payload, str):
        return "", False
    vis = evaluate_assistant_payload_visibility(
        payload,
        reply_mode=reply_mode if reply_mode in ("naive", "prefix", "bridge") else None,
        non_human_wake=bool(non_human),
        explicit_visibility=bool(explicit),
        source=source if isinstance(source, str) else None,
    )
    return vis.display_text, vis.user_facing


async def _wait_for_streamed_text(
    lines: AsyncIterator[str], expected: str
) -> tuple[list[str], str]:
    shown: list[str] = []
    items: dict[str, dict[str, JsonValue]] = {}
    buffers: dict[str, str] = {}
    while True:
        name, data = await _next_event(lines)
        if name == "item_upsert":
            item = _VALUES.validate_python(data["item"])
            if not str(item["item_id"]).startswith("preview:"):
                continue
            shown.append(str(item["payload"]))
            if item["kind"] != "assistant_message":
                continue
            item_id = str(item["item_id"])
            if item["status"] == "streaming":
                items[item_id] = item
                buffers[item_id] = str(item["payload"])
            display_text, user_facing = _item_visibility(item)
            if user_facing and expected in display_text:
                return shown, item_id
        elif name == "item_delta":
            item_id = str(data["item_id"])
            if item_id in buffers:
                buffers[item_id] += str(data["delta"])
                display_text, user_facing = _item_visibility(
                    {**items[item_id], "payload": buffers[item_id]}
                )
                if user_facing and expected in display_text:
                    return shown, item_id


async def test_live_chat_stream_forwards_only_scoped_provider_items(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = (tmp_path / "source").resolve(), (tmp_path / "target").resolve()
    source.mkdir()
    target.mkdir()
    origin_port, host_port, origin_peer, host_peer, source_gateway, target_gateway = (
        unused_tcp_port_factory() for _ in range(6)
    )
    origin, host = configure_user_relay(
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
    watch = f"{_AGENT_ROUTE}/stream"
    await _authorize_live_chat(client, ingress, watch)
    async with client.stream("GET", f"{ingress}{watch}?after_rev=0") as remote:
        assert remote.status_code == 200
        assert remote.headers["cache-control"] == "no-store, no-transform"
        assert remote.headers["x-accel-buffering"] == "no"
        remote_lines = remote.aiter_lines()
        async with client.stream("GET", f"{host}{watch}?after_rev=0") as local:
            local_lines = local.aiter_lines()
            reply = await client.post(
                f"{ingress}{_AGENT_ROUTE}/inbox",
                json={
                    "operation_key": "node-send-v2:00000000-0000-4000-a000-00000000f011",
                    "content": "fixture stream reply",
                },
            )
            assert reply.status_code == 200, reply.text
            async with asyncio.timeout(15):
                local_steps, local_preview = await _wait_for_streamed_text(
                    local_lines, "first second"
                )
                remote_steps, remote_preview = await _wait_for_streamed_text(
                    remote_lines, "first second"
                )
            assert local_preview == remote_preview
            _assert_scoped_preview(local_steps)
            _assert_scoped_preview(remote_steps)
            before = timeline_rows(await client.get(f"{ingress}{_AGENT_ROUTE}/timeline"))
            assert [item["kind"] for item in before] == ["user_message"]
            await _assert_queued_live_head(
                client, ingress, local_lines, remote_lines, remote_preview
            )
        (workspace_dir,) = (target / ".claude" / "projects").iterdir()
        (workspace_dir / "release-stream-fixture").touch()
    await _assert_settled_stream_quote(client, ingress)


async def _assert_settled_stream_quote(client: httpx.AsyncClient, ingress: str) -> None:
    settled = await get_when(
        client,
        f"{ingress}{_AGENT_ROUTE}/timeline",
        lambda response: (
            response.is_success
            and any(
                item["kind"] == "assistant_message"
                and _item_visibility(item)[1] is True
                and _item_visibility(item)[0] == "first second"
                for item in timeline_rows(response)
            )
        ),
    )
    user_items = [item for item in timeline_rows(settled) if item["kind"] == "user_message"]
    assert len(user_items) == 2
    quoted_user = next(item for item in user_items if item["payload"] == "second tab message")
    assert _VALUES.validate_python(quoted_user["meta"])["quote"] == _STREAM_QUOTE


def _assert_scoped_preview(shown: list[str]) -> None:
    assert any("private plan" in text for text in shown)
    assert all("private child" not in text for text in shown)


_STREAM_QUOTE = {"role": "assistant", "text": "first"}


async def _assert_queued_live_head(
    client: httpx.AsyncClient,
    ingress: str,
    local_lines: AsyncIterator[str],
    remote_lines: AsyncIterator[str],
    preview_id: str,
) -> None:
    url = f"{ingress}{_AGENT_ROUTE}/inbox"
    queued_key = user_key("enqueue behind active provider")
    body = {"operation_key": queued_key, "content": "second tab message", "delivery": "queue"}
    linked = await client.post(
        url, json={**body, "quote": {**_STREAM_QUOTE, "source_item_id": preview_id}}
    )
    assert linked.status_code == 409 and linked.json()["code"] == "quote_unavailable"
    queued = await client.post(url, json={**body, "quote": _STREAM_QUOTE})
    assert queued.status_code == 200, queued.text
    expected_send_id = queued_key.replace("node-send-v2:", "web-send:")

    def _is_queued(item: dict[str, JsonValue]) -> bool:
        return item["kind"] == "user_message" and item["payload"] == "second tab message"

    async with asyncio.timeout(10):
        _ = await _wait_for_upsert_item(local_lines, _is_queued)
        _ = await _wait_for_upsert_item(remote_lines, _is_queued)
    busy = timeline_rows(await client.get(f"{ingress}{_AGENT_ROUTE}/timeline"))
    queued_item = next(item for item in busy if item["payload"] == "second tab message")
    assert queued_item["status"] == "pending"
    meta = _VALUES.validate_python(queued_item["meta"])
    assert meta["browser_send_id"] == expected_send_id
    assert meta["quote"] == _STREAM_QUOTE


async def _authorize_live_chat(client: httpx.AsyncClient, ingress: str, watch: str) -> None:
    roster = f"{ingress}{LIVE_LIST}"
    _ = await agent_list_when(client, lambda response: response.status_code == 401, roster)
    assert (await client.get(f"{ingress}{watch}")).status_code == 401
    client.headers["Authorization"] = f"Bearer {HOST_TOKEN}"
    _ = await agent_list_when(
        client,
        lambda response: (
            response.status_code == 200 and bool(_VALUES.validate_json(response.content)["agents"])
        ),
        roster,
        hosts=2,
    )
    assert (await client.get(f"{ingress}/api/agents/{OTHER_AGENT}/stream")).status_code == 404


async def _assert_workspace_read(client: httpx.AsyncClient, workspace: Path) -> None:
    root = f"{_AGENT_ROUTE}/workspace"
    to_user = f"{root}/to-user"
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
    assert (await client.get(to_user + "?generation=0")).status_code == 200
    assert (await client.get(f"{root}/ongoing")).status_code == 422
    assert (await client.get(f"{root}/other")).status_code == 422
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
    origin, host = configure_user_relay(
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
    document = f"{_AGENT_ROUTE}/workspace/to-user"
    async with (
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            trust_env=False,
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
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
            await _assert_workspace_read(client, agent_workspace_path(target, AGENT))


# meiva:note
# Another host's viewer keeps a conversation stream open for as long as the chat is on screen; the host that serves it must still exit on SIGTERM, within the 10 seconds `serve_fixture` also allows.
async def test_a_host_stops_while_a_peer_watches_a_conversation(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    origin_port, host_port, origin_peer, host_peer = tuple(
        unused_tcp_port_factory() for _ in range(4)
    )
    _, host = configure_user_relay(
        source, target, origin_port, host_port, origin_peer, host_peer, host_peer
    )
    async with (
        serve_fixture(target, "host.log", partial(start_host, target, host)) as process,
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{host_peer}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
        ) as peer,
    ):
        _ = await get_when(peer, "/healthz", lambda r: r.status_code == 200)
        watch = {"ingress": "air", "agent": str(AGENT)}
        async with peer.stream("POST", "/host-local/user-peer-stream", json=watch) as stream:
            assert stream.status_code == 200
            process.terminate()
            assert await asyncio.wait_for(process.wait(), 10) == 0
